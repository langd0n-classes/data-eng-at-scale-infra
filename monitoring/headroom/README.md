# Headroom

Read-only report of CPU and memory requests against node capacity.

The scheduler places pods by their requests, not by live usage. A cluster can
be mostly idle and still leave a pod `Pending` when no single node has enough
unrequested CPU or memory. `headroom.py` shows, per node, allocatable
capacity, requested, and free, then checks whether any schedulable node can
fit one pod of a given size.

## Run

```bash
python3 monitoring/headroom/headroom.py --cpu 1 --memory 2Gi
```

| Option | Default | Meaning |
|--------|---------|---------|
| `--cpu`, `--memory` | `500m`, `1Gi` | Pod size for the fit check |
| `--top` | `10` | Namespaces to list, by CPU requests |
| `--context` | current | kubectl context |
| `--nodes-json`, `--pods-json` | — | Read saved `kubectl get ... -o json` output instead of calling kubectl |

Exit status: `0` when a schedulable node fits the pod, `1` when none does, `2`
on an error. The exit status lets a CronJob or a script alert on it.

Needs Python 3 (standard library only) and `kubectl` with read access to
nodes and pods in all namespaces.

## What counts

- A node is schedulable when it is `Ready`, not cordoned, and has no
  `NoSchedule` or `NoExecute` taint. Tolerations are not checked, so a pod
  that tolerates a node's taint may still fit there.
- Pod requests follow the scheduler: the larger of the biggest init container
  and the sum of the app containers, with restartable init containers
  (sidecars) added, plus `spec.overhead`.
- Pods in phase `Succeeded` or `Failed` do not count.
- Node affinity, pod anti-affinity, and topology spread are not checked.

## Test

```bash
cd monitoring/headroom && python3 -m unittest test_headroom.py
```
