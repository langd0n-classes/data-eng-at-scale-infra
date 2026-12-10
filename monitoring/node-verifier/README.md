# Node verifier

Holds a new node out of scheduling until it has pulled an image from each
registry your workloads use. Plain Kubernetes: a startup taint, a DaemonSet,
and RBAC to patch nodes.

A node can be `Ready` and still fail every pull from one registry, for example
when the registry refuses the node's IP address. Readiness does not test
registry access, so the scheduler places pods there and they sit in
`ImagePullBackOff`. A digest-pinned image with `IfNotPresent` can hide the
problem on nodes that already have the image cached.

## How it works

1. A new node joins with the taint `node-verifier/unverified:NoSchedule`.
   Ordinary pods are not scheduled there.
2. The `node-verifier` DaemonSet tolerates the taint. Its init containers each
   pull one image with `imagePullPolicy: Always` and run a trivial command.
3. When all init containers succeed, the main container removes the taint and
   labels the node `node-verifier/verified=true`, in one patch. Other taints
   stay.
4. The DaemonSet's node affinity excludes nodes labeled `verified=true`, so the
   controller deletes the pod. A verified node runs no verifier pod.

If a pull fails, the verifier pod stays in `Init:ErrImagePull` or
`Init:ImagePullBackOff` and the node keeps the taint. The kubelet retries with
backoff, so the node is released if the registry starts to answer.

## Install

```bash
kubectl apply -f monitoring/node-verifier/node-verifier.yaml
```

The DaemonSet runs once on each existing node and labels it. Existing nodes
have no taint, so they keep taking pods while it runs; a verifier pod stuck in
`Init:ImagePullBackOff` there shows a node that cannot reach a registry.

Then make new nodes join with the taint. Without the taint the verifier still
runs and labels the node, but it does not hold pods off the node.

### Add the startup taint at node creation

The taint must be on the node when it registers. Adding it later leaves a
window where pods can be scheduled.

kubeadm (`JoinConfiguration`):

```yaml
nodeRegistration:
  taints:
    - key: node-verifier/unverified
      effect: NoSchedule
```

kubelet flag: `--register-with-taints=node-verifier/unverified=:NoSchedule`

Kind: put the `JoinConfiguration` above in a worker's `kubeadmConfigPatches`
(see `kind-test.sh`).

Managed node pools: most providers let a node pool template set initial
taints and labels. Set the taint there. Check whether the provider re-applies
template taints to existing nodes on update. If it does, verified nodes get
the taint back and stay tainted until you remove their label (see "Verify a
node again").

## Check status

```bash
# Nodes still waiting, and their verifier pods
kubectl get nodes -l 'node-verifier/verified!=true'
kubectl get pods -n node-verifier -o wide

# Which registry failed
kubectl describe pod -n node-verifier POD
```

## Change the registry list

Edit the init containers in `node-verifier.yaml`. Use one small image per
registry your workloads pull from. Keep `imagePullPolicy: Always`; without it a
cached image passes the check.

A change applies to new nodes only. Nodes already labeled verified are not
checked again. To check one with the new list, apply the change and then
verify the node again as below. A node that is being verified while the
change rolls out can pass with either list.

## Verify a node again

Check that no verifier pod is on the node, taint it, then remove the label. Removing the label alone runs the
check but does not keep pods off the node while it runs.

```bash
# No verifier pod may be left on the node. An old one could remove the new
# taint or release the node with the old registry list. Wait until this
# prints nothing:
kubectl -n node-verifier get pods --field-selector spec.nodeName=NODE --no-headers
kubectl taint node NODE node-verifier/unverified=:NoSchedule
kubectl label node NODE node-verifier/verified-
```

If something adds the taint back to a node that is still labeled verified (for
example a node pool update that re-applies its template taints), the verifier
does not run there and the node stays tainted. Remove the label to run the
check and release the node.

## Caveats

- DaemonSets that every node needs (CNI, kube-proxy, CSI, log agents) must
  tolerate the taint. Most system DaemonSets tolerate all taints
  (`operator: Exists`); check yours with
  `kubectl get ds -A -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.template.spec.tolerations}{"\n"}{end}'`.
- If the DaemonSet is not deployed, or cannot be scheduled, tainted nodes never
  take pods.
- The taint keeps out only pods that do not tolerate it. A pod that tolerates
  all taints, or that sets `spec.nodeName` directly, can still start on an
  unverified node.
- The check covers registry pulls only. It does not test other egress, DNS for
  other hosts, or storage attach.
- The verifier needs `get` and `patch` on nodes. Only the release container
  mounts the ServiceAccount token; the probe images get none. Any pod in the
  `node-verifier` namespace that uses the ServiceAccount can untaint any node.
- The startup taint key is reserved for this use. The verifier removes the
  `NoSchedule` taint with that key and keeps taints with other effects.

## Test with Kind

`kind-test.sh` creates a three-node Kind cluster with two tainted workers. One
worker gets an extra init container with an image that cannot be pulled. The
script checks that the good worker is released and the other one stays
tainted, then deletes the cluster.

```bash
./monitoring/node-verifier/kind-test.sh            # docker
KIND_EXPERIMENTAL_PROVIDER=podman ./monitoring/node-verifier/kind-test.sh
```

Needs `kind`, `kubectl`, `python3`, and network access to the registries in
the manifest.
