"""Unique event IDs, the startup read of the raw topic, and the rare duplicates."""
import collections
import json
import os
import sys
import threading
import time

os.environ['EVENT_RATE_PER_SEC'] = '1.5'
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

import event_generator as eg  # noqa: E402

ID_RE = {'visit_id': 'V', 'admission_id': 'HA', 'vaccination_id': 'VAC',
         'incident_id': 'EI', 'report_id': 'GHR'}


class Fut:
    def add_callback(self, cb, *a, **k):
        return self

    def add_errback(self, cb, *a, **k):
        return self


class Prod:
    def __init__(self):
        self.sent = []

    def send(self, topic, value=None, key=None):
        self.sent.append((topic, key, json.dumps(value, sort_keys=True)))
        return Fut()

    def flush(self, timeout=None):
        pass


def test_sequencer_issues_ascending_ids_and_skips_used_ones():
    seq = eg.IdSequencer()
    for n in (100000, 100002, 100003):
        seq.mark_event({'visit_id': f"V{n}"})
    assert [seq.next('V') for _ in range(3)] == ['V100001', 'V100004', 'V100005']
    assert seq.next('EI') == 'EI100000'   # each type counts on its own


def test_mark_event_ignores_ids_that_do_not_fit():
    seq = eg.IdSequencer()
    for bad in ({'visit_id': 'V12'}, {'visit_id': 'X100000'}, {'visit_id': 7}, {'visit_id': 'V099999'},
                {'visit_id': 'V1000000'}, {'visit_id': 'VAC100000'}, 'not a dict', None):
        seq.mark_event(bad)
    assert seq.next('V') == 'V100000'


def test_sequencer_returns_none_when_every_number_is_used(monkeypatch):
    monkeypatch.setattr(eg, 'ID_HIGH', eg.ID_LOW + 1)
    seq = eg.IdSequencer()
    assert [seq.next('V'), seq.next('V'), seq.next('V')] == ['V100000', 'V100001', None]
    assert seq.next('V') is None


def test_ids_are_assigned_at_send_time_and_never_repeat(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    gen = eg.EventGenerator()
    gen.ids = eg.IdSequencer()
    seen = collections.defaultdict(set)
    for _ in range(3000):
        ev = gen.generate_event()
        gen._assign_unique_ids(ev)
        for field, prefix in ID_RE.items():
            if field in ev:
                assert ev[field].startswith(prefix) and len(ev[field]) == len(prefix) + 6
                assert ev[field] not in seen[field], f"{field} {ev[field]} repeated"
                seen[field].add(ev[field])
    assert all(seen.values())
    # the first IDs are the lowest unused, so the sequence counts up from the bottom
    assert min(seen['visit_id']) == 'V100000'


def test_building_events_does_not_use_up_ids_so_a_queued_event_cannot_collide(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    gen = eg.EventGenerator()
    gen.ids = eg.IdSequencer()
    for _ in range(200):
        gen.generate_event()                   # the pool builds hours ahead
    assert gen.ids.next('V') == 'V100000'      # nothing was issued yet


def test_a_second_pod_starts_after_the_first_pods_sent_ids_and_ignores_its_queue(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    monkeypatch.setattr(eg, 'EVENT_RATE_PER_SEC', 1000.0)
    monkeypatch.setattr(eg, 'BAD_EVENT_RATE', 0.0)
    monkeypatch.setattr(eg, 'DUPLICATE_RATE', 0.0)
    a = eg.EventGenerator()
    a.ids = eg.IdSequencer()
    a._fill_pool(400)                          # a long queue, as the refill thread builds
    prod = Prod()
    a.producers = {'team00': prod}
    a.running = True
    t = threading.Thread(target=a.emit_thread_worker, daemon=True)
    t.start()
    deadline = time.time() + 30
    while len(prod.sent) < 60 and time.time() < deadline:
        time.sleep(0.01)
    a.running = False
    time.sleep(0.1)
    topic = [json.loads(v) for _, _, v in prod.sent]
    # pod B reads what A sent, as the startup read does, and ignores A's unsent queue
    FakeConsumer.topic_values = [json.dumps(e).encode() for e in topic]
    monkeypatch.setattr(eg, 'KafkaConsumer', FakeConsumer)
    monkeypatch.setattr(eg, 'TopicPartition', FakeTP)
    b = eg.EventGenerator()
    b.ids = eg.IdSequencer()
    eg.scan_used_ids('k:9092', 't', b.ids)
    sent_ids = {(f, e[f]) for e in topic for f in ID_RE if f in e}
    for _ in range(300):
        ev = b.generate_event()
        b._assign_unique_ids(ev)
        for f in ID_RE:
            if f in ev:
                assert (f, ev[f]) not in sent_ids, f"{f} {ev[f]} was already sent by pod A"


def test_without_a_sequencer_ids_are_random_as_before(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    gen = eg.EventGenerator()
    assert gen.ids is None
    ev = None
    while ev is None or 'visit_id' not in ev:
        ev = gen.generate_event()
    assert len(ev['visit_id']) == 7


def test_backfill_style_generator_without_init_still_makes_ids():
    gen = eg.EventGenerator.__new__(eg.EventGenerator)   # no __init__, as backfill_history does
    assert gen._new_id('V').startswith('V')


class FakeTP:
    def __init__(self, topic, partition):
        self.topic, self.partition = topic, partition

    def __hash__(self):
        return hash((self.topic, self.partition))

    def __eq__(self, other):
        return (self.topic, self.partition) == (other.topic, other.partition)


class FakeConsumer:
    topic_values = []

    def __init__(self, **kw):
        self.pos = 0

    partitions = {0}

    def partitions_for_topic(self, topic):
        return self.partitions

    def assign(self, tps):
        self.tp = tps[0]

    def seek_to_beginning(self, *tps):
        pass

    def seek(self, tp, offset):
        self.pos = offset

    def end_offsets(self, tps):
        return {self.tp: len(self.topic_values)}

    def position(self, tp):
        return self.pos

    def poll(self, timeout_ms=0):
        batch = [type('R', (), {'value': v})() for v in self.topic_values[self.pos:self.pos + 2]]
        self.pos += len(batch)
        return {self.tp: batch} if batch else {}

    def close(self):
        pass


def test_scan_marks_every_id_in_the_topic_and_skips_bad_records(monkeypatch):
    FakeConsumer.topic_values = [
        json.dumps({'event_type': 'clinic_visit', 'visit_id': 'V100000'}).encode(),
        b'not json at all',
        json.dumps({'event_type': 'symptom_report', 'patient_id': 'P12345'}).encode(),
        json.dumps({'event_type': 'vaccination', 'vaccination_id': 'VAC100001'}).encode(),
    ]
    monkeypatch.setattr(eg, 'KafkaConsumer', FakeConsumer)
    monkeypatch.setattr(eg, 'TopicPartition', FakeTP)
    seq = eg.IdSequencer()
    count, ends = eg.scan_used_ids('k:9092', 'events.team00.raw', seq)
    assert count == 4 and ends == {0: 4}
    assert seq.next('V') == 'V100001' and seq.next('VAC') == 'VAC100000' and seq.next('VAC') == 'VAC100002'


def test_a_failed_scan_falls_back_to_random_ids_and_still_starts_emitting(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {'team00': 'k0:9092'})
    gen = eg.EventGenerator()
    monkeypatch.setattr(eg, 'scan_used_ids', lambda *a, **k: (_ for _ in ()).throw(TimeoutError('slow')))
    started = []
    gen._start_event_threads = lambda: started.append(True)
    gen._prepare_ids_then_emit()
    assert gen.ids is None and started == [True]


def test_scan_reads_the_state_teams_raw_topic(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {'team01': 'k1:9092', 'team00': 'k0:9092'})
    assert eg.EventGenerator()._id_scan_source() == ('k0:9092', 'events.team00.raw')


def test_ready_waits_for_emission(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    gen = eg.EventGenerator()
    gen.producers = {'team01': Prod()}
    monkeypatch.setattr(eg, '_generator', gen)
    assert eg.ready()[1] == 503
    gen.emitting = True
    assert eg.ready()[1] == 200


def _run_emit(monkeypatch, rate, n_events):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    monkeypatch.setattr(eg, 'EVENT_RATE_PER_SEC', 1000.0)
    monkeypatch.setattr(eg, 'BAD_EVENT_RATE', 0.0)
    monkeypatch.setattr(eg, 'DUPLICATE_RATE', rate)
    gen = eg.EventGenerator()
    gen._fill_pool(n_events)
    prod = Prod()
    gen.producers = {'team01': prod}
    gen.running = True
    t = threading.Thread(target=gen.emit_thread_worker, daemon=True)
    t.start()
    deadline = time.time() + 30
    while gen.event_pool.qsize() and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)
    gen.running = False
    return prod.sent


def test_duplicates_are_byte_identical_and_rare(monkeypatch):
    sent = _run_emit(monkeypatch, 0.2, 300)
    counts = collections.Counter(v for _, _, v in sent)
    dupes = [v for v, c in counts.items() if c > 1]
    assert dupes, "a 20% rate over 300 events must resend some"
    assert 300 < len(sent) < 300 + 150                   # about a fifth more, never a flood
    assert len(counts) == 300                            # every resend repeats an event already sent
    assert max(counts.values()) == 2                     # an event is resent at most once


def test_no_duplicates_when_the_rate_is_zero(monkeypatch):
    sent = _run_emit(monkeypatch, 0.0, 100)
    counts = collections.Counter(v for _, _, v in sent)
    assert len(sent) == 100 and max(counts.values()) == 1


def utc(*a):
    return eg.datetime(*a, tzinfo=eg.timezone.utc)


def test_duplicate_rate_follows_the_schedule_in_hours_from_the_start(monkeypatch):
    start = utc(2026, 12, 1, 14, 7)
    monkeypatch.setattr(eg, 'DUPLICATE_START', start)
    monkeypatch.setenv('DUPLICATE_RATE_STEPS', '103.3=0.004, 41.7=0.002')
    steps = eg._duplicate_rate_steps()
    assert [v for _, v in steps] == [0.002, 0.004]       # sorted by hours
    monkeypatch.setattr(eg, 'DUPLICATE_RATE_STEPS', steps)
    monkeypatch.setattr(eg, 'DUPLICATE_RATE', 0.001)
    assert eg.duplicate_rate_at(utc(2026, 12, 1, 14, 6)) == 0.001
    assert eg.duplicate_rate_at(utc(2026, 12, 1, 14, 8)) == 0.001
    assert eg.duplicate_rate_at(start + eg.timedelta(hours=41.69)) == 0.001
    assert eg.duplicate_rate_at(start + eg.timedelta(hours=41.7)) == 0.002
    assert eg.duplicate_rate_at(start + eg.timedelta(hours=103.3)) == 0.004
    assert eg.duplicate_rate_at(start + eg.timedelta(days=30)) == 0.004


def test_a_bad_duplicate_schedule_stops_the_generator_at_startup(monkeypatch):
    monkeypatch.setattr(eg, 'DUPLICATE_START', utc(2026, 12, 1, 14, 7))
    for bad in ('soon=0.1', 'inf=0.1', '1e300=0.1', 'nan=0.1', '5=2', '5', '5=x', '-1=0.1', '5=0.1,', ',5=0.1', '5=0.1,,6=0.2', ', ,'):
        errors = []
        monkeypatch.setattr(eg, 'CONFIG_ERRORS', errors)
        monkeypatch.setenv('DUPLICATE_RATE_STEPS', bad)
        assert eg._duplicate_rate_steps() == [] and len(errors) == 1, bad


def test_steps_without_a_start_time_stop_the_generator(monkeypatch):
    errors = []
    monkeypatch.setattr(eg, 'CONFIG_ERRORS', errors)
    monkeypatch.setattr(eg, 'DUPLICATE_START', None)
    monkeypatch.setenv('DUPLICATE_RATE_STEPS', '5=0.1')
    assert eg._duplicate_rate_steps() == [] and 'DUPLICATE_START' in errors[0]


def test_unset_or_blank_schedule_changes_nothing(monkeypatch):
    for value in (None, '', '   '):
        errors = []
        monkeypatch.setattr(eg, 'CONFIG_ERRORS', errors)
        if value is None:
            monkeypatch.delenv('DUPLICATE_RATE_STEPS', raising=False)
        else:
            monkeypatch.setenv('DUPLICATE_RATE_STEPS', value)
        assert eg._duplicate_rate_steps() == [] and errors == []


def test_tail_scan_catches_ids_written_after_the_first_read(monkeypatch):
    FakeConsumer.topic_values = [json.dumps({'visit_id': 'V100000'}).encode()]
    monkeypatch.setattr(eg, 'KafkaConsumer', FakeConsumer)
    monkeypatch.setattr(eg, 'TopicPartition', FakeTP)
    seq = eg.IdSequencer()
    _, ends = eg.scan_used_ids('k:9092', 't', seq)
    # the old pod writes after the first read, before this pod emits
    FakeConsumer.topic_values.append(json.dumps({'visit_id': 'V100001'}).encode())
    more, ends = eg.scan_used_ids('k:9092', 't', seq, offsets=ends)
    assert more == 1 and ends == {0: 2}
    assert seq.next('V') == 'V100002'


def test_missing_partition_metadata_is_a_failed_scan_not_an_empty_one(monkeypatch):
    class NoPartitions(FakeConsumer):
        partitions = None
    monkeypatch.setattr(eg, 'KafkaConsumer', NoPartitions)
    try:
        eg.scan_used_ids('k:9092', 't', eg.IdSequencer())
    except RuntimeError as e:
        assert 'no partition metadata' in str(e)
    else:
        raise AssertionError('an unreadable topic passed for an empty one')


def test_prepare_scans_then_rescans_the_tail_twice(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {'team00': 'k0:9092'})
    gen = eg.EventGenerator()
    calls = []

    def fake_scan(bootstrap, topic, seq, seconds=0, offsets=None):
        calls.append(offsets)
        return 5, {0: 10 * (len(calls))}
    monkeypatch.setattr(eg, 'scan_used_ids', fake_scan)
    gen._start_event_threads = lambda: None
    gen._prepare_ids_then_emit()
    assert calls == [None, {0: 10}, {0: 20}] and gen.ids is not None


def test_a_non_ascii_digit_does_not_hide_the_ids_after_it():
    seq = eg.IdSequencer()
    seq.mark_event({'visit_id': 'V\u0660\u0660\u0660\u0660\u0660\u0660', 'report_id': 'GHR100000'})
    assert seq.next('GHR') == 'GHR100001'


def test_exhaustion_is_logged_once_for_each_prefix(monkeypatch, caplog):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    monkeypatch.setattr(eg, 'ID_HIGH', eg.ID_LOW)
    gen = eg.EventGenerator()
    gen.ids = eg.IdSequencer()
    for _ in range(3):
        gen._assign_unique_ids({'visit_id': 'V555555', 'incident_id': 'EI555555'})
    errors = [r.message for r in caplog.records if 'IDs are random again' in r.message]
    assert len(errors) == 2   # V once and EI once; the first call of each takes the only number


def test_a_start_time_past_the_date_range_stops_the_generator(monkeypatch):
    errors = []
    monkeypatch.setattr(eg, 'CONFIG_ERRORS', errors)
    monkeypatch.setenv('DUPLICATE_START', '0001-01-01T00:00:00+01:00')
    assert eg._env_time('DUPLICATE_START') is None and len(errors) == 1


def test_a_resend_stops_queueing_after_its_deadline(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    gen = eg.EventGenerator()
    first, second = Prod(), Prod()
    gen.producers = {'team01': first, 'team02': second}
    gen._send_to_all_teams({'a': 1}, {}, deadline=time.monotonic() - 1)
    assert not first.sent and not second.sent
    gen._send_to_all_teams({'a': 1}, {}, deadline=time.monotonic() + 60)
    assert len(first.sent) == 1 and len(second.sent) == 1


# symptom_report_id: off until SYMPTOM_ID_START, then added at the moment of sending.

def _symptom_events(sent):
    return [json.loads(v) for _, _, v in sent if json.loads(v).get('event_type') == 'symptom_report']


def _run_emit_until(monkeypatch, gen, prod, n_sent):
    monkeypatch.setattr(eg, 'EVENT_RATE_PER_SEC', 1000.0)
    monkeypatch.setattr(eg, 'BAD_EVENT_RATE', 0.0)
    monkeypatch.setattr(eg, 'DUPLICATE_RATE', 0.0)
    gen.producers = {'team01': prod}
    gen.running = True
    t = threading.Thread(target=gen.emit_thread_worker, daemon=True)
    t.start()
    deadline = time.time() + 30
    while len(prod.sent) < n_sent and time.time() < deadline:
        time.sleep(0.01)
    gen.running = False
    t.join(5)


def test_symptom_reports_have_no_id_before_the_start_time(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    monkeypatch.setattr(eg, 'SYMPTOM_ID_START', eg.datetime.now(eg.timezone.utc) + eg.timedelta(hours=1))
    gen = eg.EventGenerator()
    gen.ids = eg.IdSequencer()
    gen._fill_pool(300)
    prod = Prod()
    _run_emit_until(monkeypatch, gen, prod, 200)
    reports = _symptom_events(prod.sent)
    assert reports and all('symptom_report_id' not in e for e in reports)
    assert gen.ids.next('SR') == 'SR100000'    # nothing was issued


def test_symptom_reports_have_no_id_when_the_start_time_is_unset(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    monkeypatch.setattr(eg, 'SYMPTOM_ID_START', None)
    gen = eg.EventGenerator()
    ev = gen.generate_symptom_report()
    gen._add_symptom_report_id(ev, eg.datetime.now(eg.timezone.utc))
    assert 'symptom_report_id' not in ev


def test_queued_symptom_reports_get_unique_ascending_ids_after_the_start_time(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    gen = eg.EventGenerator()
    gen.ids = eg.IdSequencer()
    gen._fill_pool(300)                        # queued before the start time
    monkeypatch.setattr(eg, 'SYMPTOM_ID_START', eg.datetime.now(eg.timezone.utc) - eg.timedelta(seconds=1))
    prod = Prod()
    _run_emit_until(monkeypatch, gen, prod, 300)
    reports = _symptom_events(prod.sent)
    ids = [e['symptom_report_id'] for e in reports]
    assert ids and len(ids) == len(reports)
    assert ids == [f"SR{100000 + i}" for i in range(len(ids))]     # lowest unused, in send order
    other = [json.loads(v) for _, _, v in prod.sent if json.loads(v).get('event_type') != 'symptom_report']
    assert all('symptom_report_id' not in e for e in other)


def test_symptom_report_id_follows_timestamp_in_the_event():
    gen = eg.EventGenerator.__new__(eg.EventGenerator)
    gen.ids = None
    ev = {'event_type': 'symptom_report', 'timestamp': 't', 'patient_id': 'P12345', 'age': 30}
    import unittest.mock as um
    with um.patch.object(eg, 'SYMPTOM_ID_START', eg.datetime(2026, 12, 4, tzinfo=eg.timezone.utc)):
        gen._add_symptom_report_id(ev, eg.datetime(2026, 12, 4, tzinfo=eg.timezone.utc))
    assert list(ev)[:3] == ['event_type', 'timestamp', 'symptom_report_id']
    assert ev['symptom_report_id'].startswith('SR') and len(ev['symptom_report_id']) == 8
    before = dict(ev)
    with um.patch.object(eg, 'SYMPTOM_ID_START', eg.datetime(2026, 12, 4, tzinfo=eg.timezone.utc)):
        gen._add_symptom_report_id(ev, eg.datetime(2026, 12, 5, tzinfo=eg.timezone.utc))
    assert ev == before                        # never replaced once set (a resend keeps its ID)


def test_the_startup_read_marks_symptom_report_ids():
    seq = eg.IdSequencer()
    for n in (100000, 100001, 100003):
        seq.mark_event({'event_type': 'symptom_report', 'symptom_report_id': f"SR{n}"})
    seq.mark_event({'report_id': 'SR100002'})          # another field's value is not an SR ID
    assert [seq.next('SR') for _ in range(2)] == ['SR100002', 'SR100004']
    assert seq.next('GHR') == 'GHR100000'


def test_false_alarm_symptom_reports_get_ids_after_the_start_time(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    monkeypatch.setattr(eg, 'BAD_EVENT_RATE', 0.0)
    gen = eg.EventGenerator()
    gen.ids = eg.IdSequencer()
    prod = Prod()
    gen.producers = {'team01': prod}
    monkeypatch.setattr(eg, 'SYMPTOM_ID_START', eg.datetime.now(eg.timezone.utc) + eg.timedelta(hours=1))
    gen.send_false_alarm_event('Newton')
    monkeypatch.setattr(eg, 'SYMPTOM_ID_START', eg.datetime.now(eg.timezone.utc) - eg.timedelta(seconds=1))
    gen.send_false_alarm_event('Newton')
    gen.send_false_alarm_event('Newton')
    sent = [json.loads(v) for _, _, v in prod.sent]
    assert 'symptom_report_id' not in sent[0]
    assert [e['symptom_report_id'] for e in sent[1:]] == ['SR100000', 'SR100001']


class ByteProd(Prod):
    """Serializes as the production producer does (no sorted keys), so a reordered field shows."""

    def send(self, topic, value=None, key=None):
        self.sent.append((topic, key, value if isinstance(value, bytes) else json.dumps(value)))
        return Fut()


def test_a_resend_repeats_the_symptom_report_id_byte_for_byte(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    monkeypatch.setattr(eg, 'SYMPTOM_ID_START', eg.datetime.now(eg.timezone.utc) - eg.timedelta(seconds=1))
    gen = eg.EventGenerator()
    gen.ids = eg.IdSequencer()
    gen._fill_pool(400)
    prod = ByteProd()
    monkeypatch.setattr(eg, 'EVENT_RATE_PER_SEC', 1000.0)
    monkeypatch.setattr(eg, 'BAD_EVENT_RATE', 0.0)
    monkeypatch.setattr(eg, 'DUPLICATE_RATE', 0.3)
    gen.producers = {'team01': prod}
    gen.running = True
    t = threading.Thread(target=gen.emit_thread_worker, daemon=True)
    t.start()
    deadline = time.time() + 30
    while gen.event_pool.qsize() and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)
    gen.running = False
    t.join(5)
    counts = collections.Counter(v for _, _, v in prod.sent)
    resent = [json.loads(v) for v, c in counts.items() if c == 2]
    resent_reports = [e for e in resent if e.get('event_type') == 'symptom_report']
    assert resent_reports, "a 30% rate over 400 events must resend some symptom reports"
    assert all(e['symptom_report_id'].startswith('SR') for e in resent_reports)
    ids = [json.loads(v)['symptom_report_id'] for v in counts if json.loads(v).get('event_type') == 'symptom_report']
    assert len(ids) == len(set(ids))               # each first send has its own ID
    assert max(counts.values()) == 2


def test_emit_and_false_alarm_threads_never_share_a_symptom_report_id(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    monkeypatch.setattr(eg, 'SYMPTOM_ID_START', eg.datetime.now(eg.timezone.utc) - eg.timedelta(seconds=1))
    monkeypatch.setattr(eg, 'BAD_EVENT_RATE', 0.0)
    gen = eg.EventGenerator()
    gen.ids = eg.IdSequencer()
    gen._fill_pool(600)
    prod = Prod()
    stop = threading.Event()

    def alarms():
        while not stop.is_set():
            gen.send_false_alarm_event('AlarmTown')    # not a real region, so its reports can be told apart
            time.sleep(0.002)

    a = threading.Thread(target=alarms, daemon=True)
    gen.producers = {'team01': prod}
    a.start()
    _run_emit_until(monkeypatch, gen, prod, 900)
    stop.set()
    a.join(5)
    reports = _symptom_events(prod.sent)
    alarm_ids = [e['symptom_report_id'] for e in reports if e['region'] == 'AlarmTown']
    other = [e['symptom_report_id'] for e in reports if e['region'] != 'AlarmTown']
    assert alarm_ids and other, "both threads must send symptom reports"
    ids = alarm_ids + other
    assert len(set(ids)) == len(ids)
    assert sorted(ids) == [f"SR{100000 + i}" for i in range(len(ids))]     # no gaps, no repeats


def test_a_bad_symptom_id_start_stops_the_generator(monkeypatch):
    errors = []
    monkeypatch.setattr(eg, 'CONFIG_ERRORS', errors)
    monkeypatch.setenv('SYMPTOM_ID_START', 'tonight')
    assert eg._env_time('SYMPTOM_ID_START') is None and len(errors) == 1


# schema_version: "1.1" exactly when the event carries symptom_report_id.

def test_schema_version_is_1_1_only_on_symptom_reports_with_an_id(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    gen = eg.EventGenerator()
    gen.ids = eg.IdSequencer()
    gen._fill_pool(300)
    monkeypatch.setattr(eg, 'SYMPTOM_ID_START', eg.datetime.now(eg.timezone.utc) - eg.timedelta(seconds=1))
    prod = ByteProd()
    _run_emit_until(monkeypatch, gen, prod, 300)
    events = [json.loads(v) for _, _, v in prod.sent]
    assert any(e['event_type'] == 'symptom_report' for e in events)
    for e in events:
        want = '1.1' if e['event_type'] == 'symptom_report' else '1.0'
        assert e['schema_version'] == want, e
        assert ('symptom_report_id' in e) == (want == '1.1')


def test_schema_version_stays_1_0_before_the_start_and_when_unset(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    for start in (None, eg.datetime.now(eg.timezone.utc) + eg.timedelta(hours=1)):
        monkeypatch.setattr(eg, 'SYMPTOM_ID_START', start)
        gen = eg.EventGenerator()
        gen.ids = eg.IdSequencer()
        gen._fill_pool(200)
        prod = ByteProd()
        _run_emit_until(monkeypatch, gen, prod, 200)
        assert {json.loads(v)['schema_version'] for _, _, v in prod.sent} == {'1.0'}


def test_false_alarm_reports_get_1_1_with_the_id_and_1_0_before(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    monkeypatch.setattr(eg, 'BAD_EVENT_RATE', 0.0)
    gen = eg.EventGenerator()
    gen.ids = eg.IdSequencer()
    prod = ByteProd()
    gen.producers = {'team01': prod}
    monkeypatch.setattr(eg, 'SYMPTOM_ID_START', eg.datetime.now(eg.timezone.utc) + eg.timedelta(hours=1))
    gen.send_false_alarm_event('Newton')
    monkeypatch.setattr(eg, 'SYMPTOM_ID_START', eg.datetime.now(eg.timezone.utc) - eg.timedelta(seconds=1))
    gen.send_false_alarm_event('Newton')
    first, second = (json.loads(v) for _, _, v in prod.sent)
    assert first['schema_version'] == '1.0' and 'symptom_report_id' not in first
    assert second['schema_version'] == '1.1' and second['symptom_report_id'] == 'SR100000'


def test_a_report_sent_before_the_start_and_resent_after_it_stays_1_0_without_an_id(monkeypatch):
    monkeypatch.setattr(eg, 'TEAM_KAFKA_MAPPING', {})
    monkeypatch.setattr(eg, 'SYMPTOM_ID_START', eg.datetime.now(eg.timezone.utc) + eg.timedelta(hours=1))
    monkeypatch.setattr(eg, 'EVENT_RATE_PER_SEC', 1000.0)
    monkeypatch.setattr(eg, 'BAD_EVENT_RATE', 0.0)
    monkeypatch.setattr(eg, 'DUPLICATE_RATE', 1e-12)   # nonzero, so first sends are kept for resending
    gen = eg.EventGenerator()
    gen.ids = eg.IdSequencer()
    gen._fill_pool(400)
    prod = ByteProd()
    gen.producers = {'team01': prod}
    gen.running = True
    t = threading.Thread(target=gen.emit_thread_worker, daemon=True)
    t.start()
    deadline = time.time() + 30
    while len(prod.sent) < 150 and time.time() < deadline:
        time.sleep(0.01)
    # the start passes and resends begin: every resend repeats a pre-start first send
    monkeypatch.setattr(eg, 'SYMPTOM_ID_START', eg.datetime.now(eg.timezone.utc))
    n_before = len(prod.sent)
    monkeypatch.setattr(eg, 'DUPLICATE_RATE', 1.0)
    time.sleep(0.05)
    monkeypatch.setattr(eg, 'DUPLICATE_RATE', 1e-12)
    gen.running = False
    t.join(5)
    before = {v for _, _, v in prod.sent[:n_before]}
    pre_start_resends = [json.loads(v) for _, _, v in prod.sent[n_before:] if v in before]
    assert pre_start_resends, "some pre-start events must be resent after the start"
    for e in pre_start_resends:
        assert e['schema_version'] == '1.0' and 'symptom_report_id' not in e
    for _, _, v in prod.sent[n_before:]:
        e = json.loads(v)
        assert ('symptom_report_id' in e) == (e['schema_version'] == '1.1')
