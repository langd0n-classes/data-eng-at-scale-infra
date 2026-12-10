#!/usr/bin/env bash
# Test node-verifier.yaml on a throwaway Kind cluster.
#
# The cluster has one control-plane node and two workers that join with the
# node-verifier/unverified:NoSchedule taint.
#   pass case: worker 1 is verified, untainted and labeled, and keeps its
#              other taint; a test pod schedules there.
#   fail case: a copy of the DaemonSet with an unreachable registry keeps
#              worker 2 tainted; a test pod is not scheduled there, and the
#              same pod with a toleration for the taint is.
#
# Usage: kind-test.sh
# Needs kind, kubectl, python3 and a container runtime that kind supports. For
# podman, set KIND_EXPERIMENTAL_PROVIDER=podman. The script makes a cluster
# with a new random name and deletes only that cluster at the end.
set -euo pipefail

NAME=node-verifier-test-$(date +%s)-$$-$RANDOM
HERE=$(cd "$(dirname "$0")" && pwd)
CTX=kind-$NAME
TAINT=node-verifier/unverified
KEEP=node-verifier-test/keep
LABEL=node-verifier/verified
k() { kubectl --context "$CTX" "$@"; }
fail() { echo "FAIL: $*" >&2; exit 1; }
# Taints as key:effect lines. A failed read stops the script (set -e).
taints_of() { k get node "$1" -o jsonpath='{range .spec.taints[*]}{.key}:{.effect}{"\n"}{end}'; }
has_taint() { grep -qx "$2" <<<"$1"; }
# Names of pods with label app=$1 on node $2. A failed read stops the script.
pods_on() { k -n node-verifier get pods -l "app=$1" --field-selector "spec.nodeName=$2" -o name; }

clusters=$(kind get clusters 2>/dev/null) || fail "kind get clusters failed"
if grep -qx "$NAME" <<<"$clusters"; then
  fail "a kind cluster named $NAME already exists; choose another name"
fi
cleanup() { kind delete cluster --name "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

cat <<EOF | kind create cluster --name "$NAME" --wait 120s --config=-
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
  - role: worker
    labels: {test-role: pass}
    kubeadmConfigPatches:
      - |
        kind: JoinConfiguration
        nodeRegistration:
          taints:
            - {key: $TAINT, effect: NoSchedule}
            - {key: $KEEP, effect: PreferNoSchedule}
            - {key: $TAINT, effect: PreferNoSchedule}
  - role: worker
    labels: {test-role: fail}
    kubeadmConfigPatches:
      - |
        kind: JoinConfiguration
        nodeRegistration:
          taints:
            - {key: $TAINT, effect: NoSchedule}
EOF

PASS_NODE=$(k get nodes -l test-role=pass -o jsonpath='{.items[0].metadata.name}')
FAIL_NODE=$(k get nodes -l test-role=fail -o jsonpath='{.items[0].metadata.name}')
CP_NODE=$(k get nodes -l node-role.kubernetes.io/control-plane -o jsonpath='{.items[0].metadata.name}')
echo "pass node: $PASS_NODE  fail node: $FAIL_NODE  control plane: $CP_NODE"

# Kind's control-plane node has its own NoSchedule taint, which the verifier
# does not tolerate. Label it verified so the DaemonSet skips it.
k label node "$CP_NODE" "$LABEL=true" >/dev/null

# Render the manifest, then apply it with both DaemonSets in their final form.
# The real DaemonSet skips the fail node (test-role NotIn fail). The fail node
# runs a copy whose first init container pulls from a registry that does not
# resolve.
k create --dry-run=client -o json -f "$HERE/node-verifier.yaml" \
  | python3 -c '
import copy, json, sys
# kubectl prints one JSON object per manifest document, one after another.
text, dec, items, pos = sys.stdin.read(), json.JSONDecoder(), [], 0
while text[pos:].strip():
    obj, end = dec.raw_decode(text, pos)
    items.extend(obj["items"] if obj.get("kind") == "List" else [obj])
    pos = end
    while pos < len(text) and text[pos].isspace():
        pos += 1
ds = next(i for i in items if i["kind"] == "DaemonSet")
def terms(d):
    return d["spec"]["template"]["spec"]["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"][0]["matchExpressions"]
blocked = copy.deepcopy(ds)
terms(ds).append({"key": "test-role", "operator": "NotIn", "values": ["fail"]})
blocked["metadata"]["name"] = "node-verifier-blocked"
blocked["spec"]["selector"]["matchLabels"]["app"] = "node-verifier-blocked"
blocked["spec"]["template"]["metadata"]["labels"]["app"] = "node-verifier-blocked"
terms(blocked).append({"key": "test-role", "operator": "In", "values": ["fail"]})
blocked["spec"]["template"]["spec"]["initContainers"].insert(0, {
    "name": "blocked-registry", "image": "registry.invalid/blocked:1",
    "imagePullPolicy": "Always", "command": ["true"]})
json.dump({"apiVersion": "v1", "kind": "List", "items": items + [blocked]}, sys.stdout)' \
  | k apply -f -

echo "waiting for the pass node to be verified"
for _ in $(seq 1 60); do
  [ "$(k get node "$PASS_NODE" -o jsonpath="{.metadata.labels.node-verifier/verified}")" = true ] && break
  sleep 5
done
[ "$(k get node "$PASS_NODE" -o jsonpath="{.metadata.labels.node-verifier/verified}")" = true ] \
  || { k -n node-verifier get pods -o wide; fail "pass node not labeled verified"; }
t=$(taints_of "$PASS_NODE")
has_taint "$t" "$TAINT:NoSchedule" && fail "pass node still has the taint"
has_taint "$t" "$KEEP:PreferNoSchedule" || fail "pass node lost its other taint"
has_taint "$t" "$TAINT:PreferNoSchedule" || fail "pass node lost the same-key PreferNoSchedule taint"
echo "ok: pass node labeled and untainted; other taints kept"

echo "waiting for the verifier pod on the pass node to be removed"
for _ in $(seq 1 24); do
  left=$(pods_on node-verifier "$PASS_NODE")
  [ -z "$left" ] && break
  sleep 5
done
[ -z "$left" ] || fail "verifier pod still on pass node"
echo "ok: no verifier pod left on the pass node"

echo "checking the fail node"
on_fail=$(pods_on node-verifier "$FAIL_NODE")
[ -z "$on_fail" ] || fail "the real verifier ran on the fail node"
reason=
for _ in $(seq 1 24); do
  reason=$(k -n node-verifier get pods -l app=node-verifier-blocked \
    -o jsonpath='{.items[0].status.initContainerStatuses[0].state.waiting.reason}')
  case $reason in ErrImagePull|ImagePullBackOff) break;; esac
  sleep 5
done
case $reason in ErrImagePull|ImagePullBackOff) ;; *) fail "blocked pod reason is '$reason'";; esac
# The verifier taint must be the fail node's only scheduling taint, so the
# probe below can be blocked by nothing else.
blocking=$(taints_of "$FAIL_NODE" | grep -E ':(NoSchedule|NoExecute)$' || true)
[ "$blocking" = "$TAINT:NoSchedule" ] || fail "fail node scheduling taints are '$blocking'"
[ -z "$(k get node "$FAIL_NODE" -o jsonpath="{.metadata.labels.node-verifier/verified}")" ] \
  || fail "fail node labeled verified"
echo "ok: fail node keeps the taint ($reason)"

echo "checking where an ordinary pod goes"
k run probe --image=docker.io/library/busybox:1.36 --restart=Never \
  --overrides="{\"spec\":{\"nodeSelector\":{\"kubernetes.io/hostname\":\"$PASS_NODE\"}}}" -- true >/dev/null
k run probe-fail --image=docker.io/library/busybox:1.36 --restart=Never \
  --overrides="{\"spec\":{\"nodeSelector\":{\"kubernetes.io/hostname\":\"$FAIL_NODE\"}}}" -- true >/dev/null
k wait pod/probe --for=jsonpath='{.status.phase}'=Succeeded --timeout=120s >/dev/null \
  || fail "probe pod did not run on the pass node"
msg=
for _ in $(seq 1 12); do
  msg=$(k get events --field-selector involvedObject.name=probe-fail,reason=FailedScheduling \
    -o jsonpath='{.items[*].message}')
  [ -n "$msg" ] && break
  sleep 5
done
bound=$(k get pod probe-fail -o jsonpath='{.spec.nodeName}')
[ -z "$bound" ] || fail "probe pod was bound to $bound"
grep -q "untolerated taint" <<<"$msg" || fail "no FailedScheduling event for a taint: '$msg'"
# Control: the same pod with a toleration for the verifier taint is bound to
# the fail node, so that taint alone kept the first probe off.
k run probe-tolerates --image=docker.io/library/busybox:1.36 --restart=Never \
  --overrides="{\"spec\":{\"nodeSelector\":{\"kubernetes.io/hostname\":\"$FAIL_NODE\"},\"tolerations\":[{\"key\":\"$TAINT\",\"operator\":\"Exists\",\"effect\":\"NoSchedule\"}]}}" \
  -- true >/dev/null
k wait pod/probe-tolerates --for=jsonpath='{.spec.nodeName}'="$FAIL_NODE" --timeout=60s >/dev/null \
  || fail "a pod that tolerates the verifier taint was not scheduled on the fail node"
echo "ok: pod runs on the pass node; on the fail node only a pod that tolerates the taint is scheduled"

echo "PASS"
