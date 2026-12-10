"""Unit tests for headroom.py. Run: python3 -m unittest test_headroom.py"""
import contextlib
import io
import json
import os
import tempfile
import unittest
from decimal import Decimal

import headroom as h


def node(name, cpu="4", memory="16Gi", pods="110", ready=True, cordoned=False, taints=None):
    return {
        "metadata": {"name": name},
        "spec": {"unschedulable": cordoned, "taints": taints or []},
        "status": {
            "allocatable": {"cpu": cpu, "memory": memory, "pods": pods},
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        },
    }


def pod(name, node_name, cpu=None, memory=None, ns="default", phase="Running", init=None,
        overhead=None, pod_level=None):
    req = {}
    if cpu:
        req["cpu"] = cpu
    if memory:
        req["memory"] = memory
    spec = {"nodeName": node_name, "containers": [{"name": "c", "resources": {"requests": req}}]}
    if init:
        spec["initContainers"] = init
    if overhead:
        spec["overhead"] = overhead
    if pod_level:
        spec["resources"] = {"requests": pod_level}
    return {"metadata": {"name": name, "namespace": ns}, "spec": spec, "status": {"phase": phase}}


class Quantity(unittest.TestCase):
    def test_units(self):
        self.assertEqual(h.parse_quantity("250m"), Decimal("0.25"))
        self.assertEqual(h.parse_quantity("2"), 2)
        self.assertEqual(h.parse_quantity("1Gi"), 2 ** 30)
        self.assertEqual(h.parse_quantity("1.5Gi"), 3 * 2 ** 29)
        self.assertEqual(h.parse_quantity("1G"), 10 ** 9)
        self.assertEqual(h.parse_quantity("1e3"), 1000)
        self.assertEqual(h.parse_quantity("1E"), 10 ** 18)
        self.assertEqual(h.parse_quantity(".5"), Decimal("0.5"))
        self.assertEqual(h.parse_quantity(None), 0)

    def test_rejects_bad_syntax(self):
        for bad in ("nan", "inf", "1Xi", "", "1.2.3", "Gi", "-1", "-0.0001", "1e30", "1e999999", "9Ei"):
            with self.assertRaises(h.QuantityError, msg=bad):
                h.parse_quantity(bad)

    def test_rounds_up(self):
        self.assertEqual(h.to_int("cpu", h.parse_quantity("0.0001")), 1)
        self.assertEqual(h.to_int("memory", h.parse_quantity("0.5")), 1)


class PodRequests(unittest.TestCase):
    def test_init_peak_wins(self):
        p = pod("p", "n", cpu="100m", init=[{"name": "i", "resources": {"requests": {"cpu": "1"}}}])
        self.assertEqual(h.pod_requests(p)["cpu"], 1000)

    def test_sidecar_adds(self):
        p = pod("p", "n", cpu="100m", init=[
            {"name": "s", "restartPolicy": "Always", "resources": {"requests": {"cpu": "200m"}}}])
        self.assertEqual(h.pod_requests(p)["cpu"], 300)

    def test_overhead_added(self):
        p = pod("p", "n", cpu="100m", overhead={"cpu": "50m"})
        self.assertEqual(h.pod_requests(p)["cpu"], 150)

    def test_pod_level_replaces_container_sum(self):
        # The API requires pod-level requests >= the container requests.
        p = pod("p", "n", cpu="2", memory="1Gi", pod_level={"cpu": "3"}, overhead={"cpu": "10m"})
        r = h.pod_requests(p)
        self.assertEqual(r["cpu"], 3010)
        self.assertEqual(r["memory"], 2 ** 30)

    def test_rounds_once(self):
        p = pod("p", "n", memory="0.5", overhead={"memory": "0.5"})
        self.assertEqual(h.pod_requests(p)["memory"], 1)


class Summary(unittest.TestCase):
    def test_finished_pods_ignored_and_fit(self):
        nodes = [node("a", cpu="1"), node("b", cpu="1", cordoned=True)]
        pods = [pod("r", "a", cpu="600m"), pod("done", "a", cpu="1", phase="Succeeded"),
                pod("unbound", None, cpu="1")]
        rows, by_ns = h.summarize(nodes, pods)
        self.assertEqual(rows["a"]["free"]["cpu"], 400)
        self.assertEqual(by_ns["default"]["pods"], 1)
        self.assertEqual(h.fits(rows, 401, 0), [])
        self.assertEqual(h.fits(rows, 400, 0), ["a"])

    def test_pod_slots(self):
        rows, _ = h.summarize([node("a", pods="1")], [pod("r", "a", cpu="1m")])
        self.assertEqual(h.fits(rows, 0, 0), [])

    def test_tainted_node_not_schedulable(self):
        n = node("t", taints=[{"key": "node-verifier/unverified", "effect": "NoSchedule"}])
        self.assertFalse(h.schedulable(n))
        self.assertFalse(h.schedulable(node("x", ready=False)))
        self.assertTrue(h.schedulable(node("y")))
        self.assertTrue(h.schedulable(node("z", taints=[{"key": "k", "effect": "PreferNoSchedule"}])))

    def test_report_no_fit(self):
        rows, by_ns = h.summarize([node("a", cpu="1")], [pod("r", "a", cpu="900m")])
        text, ok = h.report(rows, by_ns, 500, 0, 5)
        self.assertFalse(ok)
        self.assertIn("NO schedulable node", text)


class Cli(unittest.TestCase):
    def run_cli(self, nodes, pods, *args):
        with tempfile.TemporaryDirectory() as d:
            np, pp = os.path.join(d, "n.json"), os.path.join(d, "p.json")
            with open(np, "w") as f:
                json.dump({"items": nodes}, f)
            with open(pp, "w") as f:
                json.dump({"items": pods}, f)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = h.main(["--nodes-json", np, "--pods-json", pp, *args])
            return rc, out.getvalue(), err.getvalue()

    def test_exact_boundary_fits(self):
        rc, out, _ = self.run_cli([node("a", cpu="300m", memory="1Gi")],
                                  [pod("r", "a", cpu="100m", memory="512Mi")],
                                  "--cpu", "200m", "--memory", "512Mi")
        self.assertEqual(rc, 0, out)

    def test_one_millicore_over(self):
        rc, _, _ = self.run_cli([node("a", cpu="300m")], [pod("r", "a", cpu="100m")],
                                "--cpu", "201m", "--memory", "0")
        self.assertEqual(rc, 1)

    def test_bad_request_is_error(self):
        for args in (["--cpu=-1"], ["--cpu=-0.0001"], ["--cpu", "1e30"], ["--cpu", "1e999999"],
                     ["--cpu=9223372036854776"],
                     ["--memory", "nan"], ["--cpu", "lots"]):
            rc, _, err = self.run_cli([node("a")], [], *args)
            self.assertEqual(rc, 2, args)
            self.assertIn("headroom:", err)

    def test_malformed_record_is_error(self):
        rc, _, _ = self.run_cli([{"status": {}}], [], "--cpu", "1m")
        self.assertEqual(rc, 2)
        rc, _, _ = self.run_cli([node("a")], [{"spec": {"nodeName": "a"}, "metadata": None}])
        self.assertEqual(rc, 2)
        rc, _, _ = self.run_cli({}, [])
        self.assertEqual(rc, 2)
        bad = node("a")
        bad["metadata"]["name"] = 7
        rc, _, _ = self.run_cli([bad], [])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
