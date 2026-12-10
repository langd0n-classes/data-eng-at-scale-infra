#!/usr/bin/env python3
"""Report CPU and memory requests against node allocatable. Read only.

The scheduler places a pod by its requests, not by live usage. A cluster can be
idle and still leave a pod Pending when no single node has enough unrequested
CPU, memory, or pod slots. This report shows, per node, allocatable, the sum
of pod requests, and what is free. It then checks whether any schedulable node
can fit one pod of a given size (--cpu, --memory).

Data comes from `kubectl get nodes` and `kubectl get pods -A` as JSON, or from
saved JSON files (--nodes-json, --pods-json). Needs only the Python 3 standard
library.

Exit status: 0 when a schedulable node can fit the --cpu/--memory pod, 1 when
none can, 2 on an error.
"""
import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from decimal import ROUND_CEILING, Decimal

# Kubernetes quantity: a signed decimal number, then an exponent, a binary
# suffix, or a decimal suffix. "1E" is exa; "1E3" is an exponent.
_QUANTITY = re.compile(
    r"^([+-]?(?:\d+\.?\d*|\.\d+))(?:([eE][+-]?\d+)|(Ki|Mi|Gi|Ti|Pi|Ei)|([numkMGTPE]))?$")
_BINARY = {"Ki": 1, "Mi": 2, "Gi": 3, "Ti": 4, "Pi": 5, "Ei": 6}
_DECIMAL = {"n": -9, "u": -6, "m": -3, "k": 3, "M": 6, "G": 9, "T": 12, "P": 15, "E": 18}
GIB = 2 ** 30
RESOURCES = ("cpu", "memory")
# Largest value Kubernetes stores for a quantity (int64 in its base unit).
_MAX = Decimal(2 ** 63 - 1)


class QuantityError(ValueError):
    pass


def parse_quantity(q):
    """Kubernetes quantity -> exact Decimal (cores for cpu, bytes for memory)."""
    if q is None:
        return Decimal(0)
    s = str(q).strip()
    m = _QUANTITY.match(s)
    if not m:
        raise QuantityError(f"not a Kubernetes quantity: {q!r}")
    number, exp, binary, dec = m.groups()
    value = Decimal(number)
    if exp:
        if abs(int(exp[1:])) > 30:
            raise QuantityError(f"quantity out of range: {q!r}")
        value = value.scaleb(int(exp[1:]))
    elif binary:
        value *= Decimal(1024) ** _BINARY[binary]
    elif dec:
        value = value.scaleb(_DECIMAL[dec])
    if value < 0:
        raise QuantityError(f"quantity must not be negative: {q!r}")
    if value > _MAX:
        raise QuantityError(f"quantity out of range: {q!r}")
    return value


def to_int(res, value):
    """Round up as the scheduler does: cpu to millicores, memory to bytes."""
    if res == "cpu":
        value *= 1000
    if value > _MAX:
        raise QuantityError(f"{res} quantity out of range")
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def _request(container, res):
    return parse_quantity(((container.get("resources") or {}).get("requests") or {}).get(res))


def pod_requests(pod):
    """Effective request per resource (cpu in millicores, memory in bytes).

    Init containers run in order. A restartable init container (sidecar,
    restartPolicy Always) keeps running, so it adds to the requests of every
    later container. A regular init container needs its own request plus the
    sidecars started before it. The pod needs the larger of the biggest init
    step and (containers + all sidecars). A pod-level spec.resources.requests
    value replaces that result for its resource. spec.overhead is added on top.
    The sum is exact; it is rounded up once, at the end.
    """
    spec = pod.get("spec") or {}
    pod_level = (spec.get("resources") or {}).get("requests") or {}
    out = {}
    for res in RESOURCES:
        if res in pod_level:
            base = parse_quantity(pod_level[res])
        else:
            regular = sum((_request(c, res) for c in spec.get("containers") or []), Decimal(0))
            sidecars, init_peak = Decimal(0), Decimal(0)
            for c in spec.get("initContainers") or []:
                r = _request(c, res)
                if c.get("restartPolicy") == "Always":
                    sidecars += r
                else:
                    init_peak = max(init_peak, r + sidecars)
            base = max(init_peak, regular + sidecars)
        out[res] = to_int(res, base + parse_quantity((spec.get("overhead") or {}).get(res)))
    return out


def schedulable(node):
    """Ready, not cordoned, and no NoSchedule or NoExecute taint."""
    conds = (node.get("status") or {}).get("conditions") or []
    ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conds)
    spec = node.get("spec") or {}
    if not ready or spec.get("unschedulable"):
        return False
    return not any(t.get("effect") in ("NoSchedule", "NoExecute") for t in spec.get("taints") or [])


def summarize(nodes, pods):
    """Per-node and per-namespace request totals.

    Counts only pods bound to a listed node and not in phase Succeeded or
    Failed. Namespace totals use the same pods.
    """
    rows = {}
    for nd in nodes:
        name = nd["metadata"]["name"]
        alloc = (nd.get("status") or {}).get("allocatable") or {}
        rows[name] = {
            "schedulable": schedulable(nd),
            "alloc": {"cpu": to_int("cpu", parse_quantity(alloc.get("cpu"))),
                      "memory": to_int("memory", parse_quantity(alloc.get("memory"))),
                      "pods": to_int("pods", parse_quantity(alloc.get("pods")))},
            "used": {"cpu": 0, "memory": 0, "pods": 0},
        }
    by_ns = defaultdict(lambda: {"cpu": 0, "memory": 0, "pods": 0})
    for p in pods:
        node = (p.get("spec") or {}).get("nodeName")
        if node not in rows or (p.get("status") or {}).get("phase") in ("Succeeded", "Failed"):
            continue
        r = pod_requests(p)
        ns = p["metadata"].get("namespace", "")
        for target in (rows[node]["used"], by_ns[ns]):
            target["cpu"] += r["cpu"]
            target["memory"] += r["memory"]
            target["pods"] += 1
    for row in rows.values():
        row["free"] = {r: row["alloc"][r] - row["used"][r] for r in ("cpu", "memory", "pods")}
    return rows, dict(by_ns)


def fits(rows, cpu, memory):
    """Schedulable nodes with room for one pod (cpu millicores, memory bytes)."""
    return [n for n, r in rows.items() if r["schedulable"] and r["free"]["cpu"] >= cpu
            and r["free"]["memory"] >= memory and r["free"]["pods"] >= 1]


def report(rows, by_ns, cpu, memory, top):
    lines = []
    w = max([len(n) for n in rows] + [4])
    lines.append(f"{'NODE':<{w}}  SCHED  CPU alloc   req   free   MEM(GiB) alloc   req   free   PODS")
    for name in sorted(rows):
        r = rows[name]
        a, u, f = r["alloc"], r["used"], r["free"]
        lines.append(
            f"{name:<{w}}  {'yes' if r['schedulable'] else 'no':<5}  "
            f"{a['cpu'] / 1000:9.2f} {u['cpu'] / 1000:5.2f} {f['cpu'] / 1000:6.2f}   "
            f"{a['memory'] / GIB:14.1f} {u['memory'] / GIB:5.1f} {f['memory'] / GIB:6.1f}   "
            f"{u['pods']}/{a['pods']}")
    sched = [r for r in rows.values() if r["schedulable"]]
    for label, group in (("all nodes", list(rows.values())), ("schedulable", sched)):
        ac = sum(r["alloc"]["cpu"] for r in group)
        uc = sum(r["used"]["cpu"] for r in group)
        am = sum(r["alloc"]["memory"] for r in group)
        um = sum(r["used"]["memory"] for r in group)
        pc = f"{100 * uc / ac:.0f}%" if ac else "-"
        pm = f"{100 * um / am:.0f}%" if am else "-"
        lines.append(f"total ({label}): cpu {uc / 1000:.2f}/{ac / 1000:.2f} ({pc}), "
                     f"memory {um / GIB:.1f}/{am / GIB:.1f} GiB ({pm})")
    lines.append("")
    lines.append(f"top {top} namespaces by cpu requests (running and pending pods on listed nodes):")
    for ns, v in sorted(by_ns.items(), key=lambda kv: -kv[1]["cpu"])[:top]:
        lines.append(f"  {ns:<30} cpu {v['cpu'] / 1000:6.2f}  memory {v['memory'] / GIB:5.1f} GiB  pods {v['pods']}")
    lines.append("")
    ok = fits(rows, cpu, memory)
    want = f"{cpu / 1000:.3f} cores, {memory / GIB:.2f} GiB and one pod slot"
    if ok:
        lines.append(f"fit check: {len(ok)} schedulable node(s) have {want} free: {', '.join(sorted(ok))}")
    else:
        lines.append(f"fit check: NO schedulable node has {want} free")
    return "\n".join(lines), bool(ok)


def kubectl_json(args, kubectl, context):
    cmd = [kubectl] + (["--context", context] if context else []) + args + ["-o", "json"]
    return json.loads(subprocess.run(cmd, check=True, capture_output=True, text=True).stdout)["items"]


def load_items(path):
    with open(path) as f:
        return json.load(f)["items"]


def check_items(kind, items):
    """Reject saved data that is not a list of named objects."""
    if not isinstance(items, list):
        raise ValueError(f"{kind}: items is not a list")
    for i, obj in enumerate(items):
        if not isinstance(obj, dict) or not isinstance(obj.get("metadata"), dict) \
                or not isinstance(obj["metadata"].get("name"), str):
            raise ValueError(f"{kind}: item {i} has no metadata.name")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cpu", default="500m", help="pod size for the fit check (default 500m)")
    ap.add_argument("--memory", default="1Gi", help="pod size for the fit check (default 1Gi)")
    ap.add_argument("--top", type=int, default=10, help="namespaces to list (default 10)")
    ap.add_argument("--context", help="kubectl context")
    ap.add_argument("--kubectl", default="kubectl", help="kubectl binary (default kubectl)")
    ap.add_argument("--nodes-json", help="read nodes from this file instead of kubectl")
    ap.add_argument("--pods-json", help="read pods from this file instead of kubectl")
    a = ap.parse_args(argv)
    try:
        cpu = to_int("cpu", parse_quantity(a.cpu))
        memory = to_int("memory", parse_quantity(a.memory))
        nodes = load_items(a.nodes_json) if a.nodes_json else kubectl_json(["get", "nodes"], a.kubectl, a.context)
        pods = load_items(a.pods_json) if a.pods_json else kubectl_json(["get", "pods", "-A"], a.kubectl, a.context)
        check_items("nodes", nodes)
        check_items("pods", pods)
        rows, by_ns = summarize(nodes, pods)
        text, ok = report(rows, by_ns, cpu, memory, a.top)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError,
            subprocess.CalledProcessError) as e:
        print(f"headroom: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    print(text)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
