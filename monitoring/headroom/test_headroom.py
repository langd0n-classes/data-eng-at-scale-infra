"""Unit tests for headroom.py. Run: python3 -m unittest test_headroom.py"""
import unittest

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


def pod(name, node_name, cpu=None, memory=None, ns="default", phase="Running", init=None, overhead=None):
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
    return {"metadata": {"name": name, "namespace": ns}, "spec": spec, "status": {"phase": phase}}


class Quantity(unittest.TestCase):
    def test_units(self):
        self.assertAlmostEqual(h.parse_quantity("250m"), 0.25)
        self.assertEqual(h.parse_quantity("2"), 2.0)
        self.assertEqual(h.parse_quantity("1Gi"), 2 ** 30)
        self.assertEqual(h.parse_quantity("1G"), 1e9)
        self.assertEqual(h.parse_quantity(None), 0.0)


class PodRequests(unittest.TestCase):
    def test_init_peak_wins(self):
        p = pod("p", "n", cpu="100m", init=[{"name": "i", "resources": {"requests": {"cpu": "1"}}}])
        self.assertAlmostEqual(h.pod_requests(p)["cpu"], 1.0)

    def test_sidecar_adds(self):
        p = pod("p", "n", cpu="100m", init=[
            {"name": "s", "restartPolicy": "Always", "resources": {"requests": {"cpu": "200m"}}}])
        self.assertAlmostEqual(h.pod_requests(p)["cpu"], 0.3)

    def test_overhead_added(self):
        p = pod("p", "n", cpu="100m", overhead={"cpu": "50m"})
        self.assertAlmostEqual(h.pod_requests(p)["cpu"], 0.15)


class Summary(unittest.TestCase):
    def test_finished_pods_ignored_and_fit(self):
        nodes = [node("a", cpu="1"), node("b", cpu="1", cordoned=True)]
        pods = [pod("r", "a", cpu="600m"), pod("done", "a", cpu="1", phase="Succeeded")]
        rows, by_ns = h.summarize(nodes, pods)
        self.assertAlmostEqual(rows["a"]["free"]["cpu"], 0.4)
        self.assertEqual(by_ns["default"]["pods"], 1)
        self.assertEqual(h.fits(rows, 0.5, 0), [])
        self.assertEqual(h.fits(rows, 0.4, 0), ["a"])

    def test_tainted_node_not_schedulable(self):
        n = node("t", taints=[{"key": "node-verifier/unverified", "effect": "NoSchedule"}])
        self.assertFalse(h.schedulable(n))
        self.assertFalse(h.schedulable(node("x", ready=False)))
        self.assertTrue(h.schedulable(node("y")))

    def test_report_exit(self):
        rows, by_ns = h.summarize([node("a", cpu="1")], [pod("r", "a", cpu="900m")])
        text, ok = h.report(rows, by_ns, 0.5, 0, 5)
        self.assertFalse(ok)
        self.assertIn("NO schedulable node", text)


if __name__ == "__main__":
    unittest.main()
