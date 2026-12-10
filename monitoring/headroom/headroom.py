#!/usr/bin/env python3
"""Report CPU and memory requests against node capacity. Read only.

The scheduler places a pod by its requests, not by live usage. A cluster can be
idle and still refuse a new pod when no single node has enough unrequested CPU
or memory. This report shows, per node, allocatable capacity, the sum of pod
requests, and what is free. It also checks whether any schedulable node can
fit one pod of a given size (--cpu, --memory).

Data comes from `kubectl get nodes` and `kubectl get pods -A` as JSON, or from
saved JSON files (--nodes-json, --pods-json). Needs only the Python 3 standard
library.

Exit status: 0 when a schedulable node can fit the --cpu/--memory pod, 1 when
none can, 2 on an error.
"""
import argparse
import json
import subprocess
import sys
from collections import defaultdict

_SUFFIX = {
    "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12,
    "P": 1e15, "E": 1e18, "Ki": 2 ** 10, "Mi": 2 ** 20, "Gi": 2 ** 30,
    "Ti": 2 ** 40, "Pi": 2 ** 50, "Ei": 2 ** 60,
}
GIB = 2 ** 30


def parse_quantity(q):
    """Kubernetes quantity -> float (cores for cpu, bytes for memory)."""
    if q is None:
        return 0.0
    s = str(q).strip()
    if not s:
        return 0.0
    if s[-2:] in _SUFFIX:
        return float(s[:-2]) * _SUFFIX[s[-2:]]
    if s[-1:] in _SUFFIX:
        return float(s[:-1]) * _SUFFIX[s[-1:]]
    return float(s)


def _request(container, res):
    return parse_quantity(((container.get("resources") or {}).get("requests") or {}).get(res))


def pod_requests(pod):
    """Effective request per resource, computed the way the scheduler does.

    Init containers run in order. A restartable init container (sidecar,
    restartPolicy Always) keeps running, so it adds to the requests of every
    later container. A regular init container needs its own request plus the
    sidecars started before it. The pod needs the larger of the biggest init
    step and (containers + all sidecars). A pod-level spec.resources.requests
    raises that value if larger. spec.overhead is added on top.
    """
    spec = pod.get("spec") or {}
    pod_level = (spec.get("resources") or {}).get("requests") or {}
    out = {}
    for res in ("cpu", "memory"):
        regular = sum(_request(c, res) for c in spec.get("containers") or [])
        sidecars, init_peak = 0.0, 0.0
        for c in spec.get("initContainers") or []:
            r = _request(c, res)
            if c.get("restartPolicy") == "Always":
                sidecars += r
            else:
                init_peak = max(init_peak, r + sidecars)
        overhead = parse_quantity((spec.get("overhead") or {}).get(res))
        base = max(init_peak, regular + sidecars, parse_quantity(pod_level.get(res)))
        out[res] = base + overhead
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
    """Per-node and per-namespace request totals. Finished pods do not count."""
    rows = {}
    for nd in nodes:
        name = nd["metadata"]["name"]
        alloc = (nd.get("status") or {}).get("allocatable") or {}
        rows[name] = {
            "schedulable": schedulable(nd),
            "alloc": {r: parse_quantity(alloc.get(r)) for r in ("cpu", "memory", "pods")},
            "used": {"cpu": 0.0, "memory": 0.0, "pods": 0},
        }
    by_ns = defaultdict(lambda: {"cpu": 0.0, "memory": 0.0, "pods": 0})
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
    """Schedulable nodes that can fit one pod of the given size."""
    return [n for n, r in rows.items() if r["schedulable"] and r["free"]["cpu"] >= cpu
            and r["free"]["memory"] >= memory and r["free"]["pods"] >= 1]


def report(rows, by_ns, cpu, memory, top):
    lines = []
    w = max([len(n) for n in rows] + [4])
    lines.append(f"{'NODE':<{w}}  SCHED  CPU alloc  req   free   MEM(GiB) alloc  req   free   PODS")
    for name in sorted(rows):
        r = rows[name]
        a, u, f = r["alloc"], r["used"], r["free"]
        lines.append(
            f"{name:<{w}}  {'yes' if r['schedulable'] else 'no ':<5}  "
            f"{a['cpu']:9.2f} {u['cpu']:5.2f} {f['cpu']:6.2f}   "
            f"{a['memory'] / GIB:14.1f} {u['memory'] / GIB:5.1f} {f['memory'] / GIB:6.1f}   "
            f"{int(u['pods'])}/{int(a['pods'])}")
    sched = [r for r in rows.values() if r["schedulable"]]
    for label, group in (("all nodes", list(rows.values())), ("schedulable", sched)):
        ac = sum(r["alloc"]["cpu"] for r in group)
        uc = sum(r["used"]["cpu"] for r in group)
        am = sum(r["alloc"]["memory"] for r in group)
        um = sum(r["used"]["memory"] for r in group)
        pc = f"{100 * uc / ac:.0f}%" if ac else "-"
        pm = f"{100 * um / am:.0f}%" if am else "-"
        lines.append(f"total ({label}): cpu {uc:.2f}/{ac:.2f} ({pc}), "
                     f"memory {um / GIB:.1f}/{am / GIB:.1f} GiB ({pm})")
    lines.append("")
    lines.append(f"top {top} namespaces by cpu requests:")
    for ns, v in sorted(by_ns.items(), key=lambda kv: -kv[1]["cpu"])[:top]:
        lines.append(f"  {ns:<30} cpu {v['cpu']:6.2f}  memory {v['memory'] / GIB:5.1f} GiB  pods {v['pods']}")
    lines.append("")
    ok = fits(rows, cpu, memory)
    want = f"{cpu:.2f} cores and {memory / GIB:.2f} GiB"
    if ok:
        lines.append(f"fit check: {len(ok)} schedulable node(s) can fit a pod of {want}: {', '.join(sorted(ok))}")
    else:
        lines.append(f"fit check: NO schedulable node can fit a pod of {want}")
    return "\n".join(lines), bool(ok)


def kubectl_json(args, kubectl, context):
    cmd = [kubectl] + (["--context", context] if context else []) + args + ["-o", "json"]
    return json.loads(subprocess.run(cmd, check=True, capture_output=True, text=True).stdout)["items"]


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
        if a.nodes_json:
            nodes = json.load(open(a.nodes_json))["items"]
        else:
            nodes = kubectl_json(["get", "nodes"], a.kubectl, a.context)
        if a.pods_json:
            pods = json.load(open(a.pods_json))["items"]
        else:
            pods = kubectl_json(["get", "pods", "-A"], a.kubectl, a.context)
        cpu, memory = parse_quantity(a.cpu), parse_quantity(a.memory)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as e:
        print(f"headroom: {e}", file=sys.stderr)
        return 2
    rows, by_ns = summarize(nodes, pods)
    text, ok = report(rows, by_ns, cpu, memory, a.top)
    print(text)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
