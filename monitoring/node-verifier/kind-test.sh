#!/usr/bin/env bash
# Test node-verifier.yaml on a throwaway Kind cluster.
#
# The cluster has one control-plane node and two workers that join with the
# node-verifier/unverified:NoSchedule taint.
#   pass case: worker 1 is verified, untainted and labeled; a test pod
#              schedules there.
#   fail case: a copy of the DaemonSet with an unreachable registry keeps
#              worker 2 tainted; a test pod stays Pending.
#
# Usage: kind-test.sh [cluster-name]   (default: node-verifier-test)
# Needs kind, kubectl and a container runtime that kind supports. For podman,
# set KIND_EXPERIMENTAL_PROVIDER=podman. The script deletes the cluster at the end.
set -euo pipefail

NAME=${1:-node-verifier-test}
HERE=$(cd "$(dirname "$0")" && pwd)
CTX=kind-$NAME
TAINT=node-verifier/unverified
LABEL=node-verifier/verified
k() { kubectl --context "$CTX" "$@"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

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

# Fail case: the fail node runs a copy of the DaemonSet whose first init
# container pulls from a registry that does not resolve. The real DaemonSet
# skips that node (test-role NotIn fail).
k apply -f "$HERE/node-verifier.yaml"
k -n node-verifier patch daemonset node-verifier --type=json -p '[
  {"op":"add","path":"/spec/template/spec/affinity/nodeAffinity/requiredDuringSchedulingIgnoredDuringExecution/nodeSelectorTerms/0/matchExpressions/-",
   "value":{"key":"test-role","operator":"NotIn","values":["fail"]}}]'
k -n node-verifier get daemonset node-verifier -o json \
  | python3 -c '
import json, sys
ds = json.load(sys.stdin)
for f in ("uid", "resourceVersion", "creationTimestamp", "generation", "managedFields", "annotations"):
    ds["metadata"].pop(f, None)
ds.pop("status", None)
ds["metadata"]["name"] = "node-verifier-blocked"
ds["spec"]["selector"]["matchLabels"]["app"] = "node-verifier-blocked"
ds["spec"]["template"]["metadata"]["labels"]["app"] = "node-verifier-blocked"
ds["spec"]["template"]["spec"]["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"][0]["matchExpressions"][-1] = {
    "key": "test-role", "operator": "In", "values": ["fail"]}
ds["spec"]["template"]["spec"]["initContainers"].insert(0, {
    "name": "blocked-registry", "image": "registry.invalid/blocked:1",
    "imagePullPolicy": "Always", "command": ["true"]})
json.dump(ds, sys.stdout)' \
  | k apply -f -

echo "waiting for the pass node to be verified"
for _ in $(seq 1 60); do
  [ "$(k get node "$PASS_NODE" -o jsonpath="{.metadata.labels.node-verifier/verified}")" = true ] && break
  sleep 5
done
[ "$(k get node "$PASS_NODE" -o jsonpath="{.metadata.labels.node-verifier/verified}")" = true ] \
  || { k -n node-verifier get pods -o wide; fail "pass node not labeled verified"; }
k get node "$PASS_NODE" -o jsonpath='{.spec.taints[*].key}' | grep -q "$TAINT" \
  && fail "pass node still has the taint"
echo "ok: pass node labeled and untainted"

echo "waiting for the verifier pod on the pass node to be removed"
for _ in $(seq 1 24); do
  n=$(k -n node-verifier get pods -l app=node-verifier --field-selector "spec.nodeName=$PASS_NODE" --no-headers 2>/dev/null | wc -l)
  [ "$n" -eq 0 ] && break
  sleep 5
done
[ "$n" -eq 0 ] || fail "verifier pod still on pass node"
echo "ok: no verifier pod left on the pass node"

echo "checking the fail node"
reason=$(k -n node-verifier get pods -l app=node-verifier-blocked \
  -o jsonpath='{.items[0].status.initContainerStatuses[0].state.waiting.reason}')
case $reason in ErrImagePull|ImagePullBackOff) ;; *) fail "blocked pod reason is '$reason'";; esac
k get node "$FAIL_NODE" -o jsonpath='{.spec.taints[*].key}' | grep -q "$TAINT" \
  || fail "fail node lost the taint"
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
sleep 10
[ "$(k get pod probe-fail -o jsonpath='{.status.phase}')" = Pending ] \
  || fail "probe pod was not blocked on the fail node"
echo "ok: pod runs on the pass node and stays Pending on the fail node"

echo "PASS"
