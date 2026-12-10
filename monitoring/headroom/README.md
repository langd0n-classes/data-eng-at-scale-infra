# Headroom

Read-only report of CPU and memory requests against node allocatable.

The scheduler places pods by their requests, not by live usage. A pod can stay
`Pending` on an idle cluster when no single node has enough unrequested CPU,
memory, or pod slots. `headroom.py` shows, per node, allocatable, requested,
and free. It then checks whether any schedulable node has the CPU, memory, and
one pod slot free for a pod of a given size.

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
- Pod requests: init containers run in order. Each regular init container
  needs its own request plus the sidecars (restartable init containers)
  started before it. The app containers need their sum plus all sidecars. The
  pod request is the largest of these. A pod-level `spec.resources.requests`
  value replaces it. `spec.overhead` is added, then CPU rounds up to
  millicores and memory to bytes.
- Only pods bound to a listed node and not in phase `Succeeded` or `Failed`
  count. Namespace totals use the same pods, so they leave out unscheduled
  pods.
- Not checked: node affinity, pod anti-affinity, topology spread, extended
  resources, and resources held by an in-progress in-place resize.

## Test

```bash
cd monitoring/headroom && python3 -m unittest test_headroom.py
```
