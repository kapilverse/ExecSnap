# Phase 10 Kubernetes integration

Kubernetes now manages ExecSnap execution, checkpoint and recovery requests through
three namespaced custom resources and a reconciliation controller. A StatefulSet
runs the existing durable coordinator with TLS and persistent SQLite storage.
The native workloads run under pre-provisioned Linux node agents using the
Phase 7–9 runtime and ownership protocol.

This integration does not checkpoint arbitrary Kubernetes Pods, restore container
volumes, or move Kubernetes Services/network connections. It manages the existing
isolated ExecSnap workload profile. Kubernetes schedules the controller/coordinator
Pods; ExecSnap schedules native jobs onto its enrolled agents using capacity and
labels. Host agents can be on compatible worker machines or separate Linux hosts.

## Build and render

Requirements: a Kubernetes cluster with apiextensions.k8s.io/v1, CEL transition
validation for CRDs, namespace-scoped RBAC, and a default or selected storage class.
Use a persistent local/block filesystem supporting SQLite WAL and POSIX locks.
This phase uses one coordinator; do not scale it for high availability. A dedicated
trusted namespace is an administrative boundary: permission to create these custom
resources authorizes corresponding actions on the enrolled ExecSnap cluster.

```bash
docker build -f deploy/kubernetes/Dockerfile -t registry.example.com/execsnap:phase10 .
docker push registry.example.com/execsnap:phase10

python3 execsnap.py kubernetes-render \
  --namespace execsnap --image registry.example.com/execsnap:phase10 \
  --storage 10Gi --output /tmp/execsnap-kubernetes.json
# Add --storage-class YOUR_CLASS when the default is unsuitable.
```

The renderer emits ordinary JSON accepted by kubectl; no YAML or Kubernetes Python
package is needed. It requires an explicit image version/digest, rejects latest,
and refuses to overwrite an existing output file. Pin a registry digest for a
repeatable deployment. The image contains the control plane and uses Python's
standard library; CRIU remains installed on the native agent hosts.

## Credentials and TLS

Provision a server certificate trusted by your CA. Its SANs must cover
`execsnap-coordinator.execsnap.svc` for the rendered internal endpoint and any
external hostname used by native agents. Replace the namespace in that SAN when
using another namespace. Provision the files below through your own PKI.

```bash
kubectl create namespace execsnap
python3 execsnap.py cluster-token-create /secure/execsnap/admin.token

kubectl -n execsnap create secret generic execsnap-admin \
  --from-file=admin.token=/secure/execsnap/admin.token
kubectl -n execsnap create secret generic execsnap-tls \
  --from-file=tls.crt=/secure/execsnap/tls.crt \
  --from-file=tls.key=/secure/execsnap/tls.key \
  --from-file=ca.crt=/secure/execsnap/ca.crt

kubectl apply -f /tmp/execsnap-kubernetes.json
kubectl wait --for=condition=Established crd/execsnapexecutions.execsnap.io --timeout=90s
kubectl wait --for=condition=Established crd/execsnapcheckpoints.execsnap.io --timeout=90s
kubectl wait --for=condition=Established crd/execsnaprecoveries.execsnap.io --timeout=90s
# Once the StatefulSet has created the Pod:
kubectl -n execsnap wait --for=condition=Ready pod/execsnap-coordinator-0 --timeout=180s
kubectl -n execsnap rollout status deployment/execsnap-controller --timeout=180s
```

Both containers run as UID/GID 10001 without added capabilities, with a read-only
root filesystem. Secret volumes are read-only; an init container copies the admin
token to a memory-backed volume with mode 0600, preserving the existing token-file
checks despite projected Secret symlinks. The controller receives only the CA from
the TLS Secret, not the server's private key. The coordinator has no Kubernetes
service-account token. The controller's Role can get/list/patch these resources
and patch their status in its namespace; it cannot read Secret objects or manage
Pods/nodes. Projected Kubernetes service-account tokens are reread on every API
request to support rotation. Coordinator admin-token rotation requires restarting
both components so the copied credential is refreshed.

The Service is ClusterIP and speaks HTTPS. For native hosts outside the service
network, provide a reachable TLS endpoint/tunnel using your cluster networking.
Client certificate verification and hostname validation remain enabled. No insecure
skip-verification option is provided. The existing cluster commands and node agent
accept `--ca-file` for a private CA. For local administration:

```bash
kubectl -n execsnap port-forward service/execsnap-coordinator 8790:8790
# The certificate must also cover localhost for this example.
python3 execsnap.py cluster-nodes --url https://localhost:8790 \
  --token-file /secure/execsnap/admin.token --ca-file /secure/execsnap/ca.crt
```

## Prepare real agent hosts

Install the same project version, Python, CRIU and util-linux on each supported
Linux host. Follow PHASE6.md to capture and import compatible snapshots and
PHASE7.md to enroll agents. Keep their state directories persistent and their
node tokens mode 0600. They use scoped node credentials, not the administrator
credential given to the controller.

```bash
python3 execsnap.py cluster-node-add node-a --capacity 2 \
  --node-token-file /secure/execsnap/node-a.token \
  --url https://coordinator.example.com:8790 \
  --token-file /secure/execsnap/admin.token --ca-file /secure/execsnap/ca.crt

# On node-a, after securely provisioning its own token and CA:
sudo python3 node_agent.py --node node-a --store /var/lib/execsnap-node \
  --coordinator https://coordinator.example.com:8790 \
  --token-file /etc/execsnap/node.token --ca-file /etc/execsnap/ca.crt
```

There is no privileged DaemonSet that modifies host installations or shares all
node credentials. Host agent provisioning and process supervision remain explicit
administrative steps. Existing lease fencing continues if a Pod restarts or the
coordinator becomes unreachable. An outage longer than a lease stops the affected
native namespaces and requires the normal ownership reconciliation procedure.

## Submit Kubernetes resources

Copy deploy/kubernetes/examples.json and replace the identity placeholder and node
selection. The identity must come from the verified snapshot reference already
provisioned onto the selected agents. For example, on an administrator host:

```bash
export EXECSNAP_STORE=/var/lib/execsnap-admin
python3 execsnap.py migration-check base
python3 -c "import execsnap; from coordination import snapshot_identity; print(snapshot_identity(execsnap.read_ref('base')))"
```

Use the resulting 64-character value in `ExecSnapExecution.spec.identity`, then
apply your edited examples:

```bash
kubectl apply -f /path/to/edited-examples.json
kubectl -n execsnap get execsnapexecutions,execsnapcheckpoints,execsnaprecoveries
kubectl -n execsnap get execsnapexecution experiment-a -o json
```

| Resource | Spec | Behavior |
| --- | --- | --- |
| ExecSnapExecution | snapshot, identity, optional node and labels | Creates one fresh native execution |
| ExecSnapCheckpoint | executions (1–32 names in the same namespace), optional timeout | Waits for running executions, then creates a Phase 8 set |
| ExecSnapRecovery | checkpointSet (name in the same namespace), mode branch/rollback, optional timeout | Waits for a committed/released set, then runs Phase 9 |

Names used in references must be DNS labels of at most 63 characters. Execution
node IDs and labels are ExecSnap placement identifiers, not Kubernetes node names
or Pod labels. Capacity two is needed for a live original plus a branch on a node.
Checkpoint/recovery timeout is 5–3600 seconds; the timeout starts when the native
coordinator accepts the request, after Kubernetes dependencies are ready.

Specs are immutable. Make a new resource for another attempt or a changed request.
The controller derives idempotency keys and run names from the Kubernetes-assigned
UID, binds status to the coordinator identity, and saves the exact request before
submitting it. Lost responses and controller restarts retry that same request.
Referenced external IDs are pinned in the saved intent; deleting/recreating a
reference name cannot retarget an existing operation. Failed operations are not
automatically rerun as new generations.

Status includes phase/state, externalID, observedGeneration, coordinator clusterID,
and any current error. Checkpoints expose released and manifestHash; recoveries
also expose decision and member lineage. Use the existing cluster CLI/API with
those external IDs for event history and ownership inspection.

## Delete and retain safely

```bash
kubectl -n execsnap delete execsnaprecovery branch-001
kubectl -n execsnap delete execsnapcheckpoint save-001
kubectl -n execsnap delete execsnapexecution experiment-a
```

The controller installs `execsnap.io/execution-cleanup` before any native mutation.
Deletion looks up the UID's existing request without creating a new operation.
Executions wait for confirmed terminal ownership, recovery groups wait for all
replacement cleanup, and open checkpoint barriers abort and finish release.
Unknown/offline ownership keeps the finalizer and capacity reservation. Do not
force-remove it; reconcile the agent or independently verify shutdown and use
`cluster-fence --confirmed-stopped` as described in PHASE7.md.

Deleting a committed checkpoint CR retains its immutable native manifest,
artifacts and retention pins. Deleting a recovery cannot undo already executed
external side effects. Rollback targets the originals in the saved set, not
unrelated branches. The Phase 8/9 workload and consistency limits still apply.

Before uninstalling the controller or deleting its namespace, delete the custom
resources and wait for their finalizers to finish. Keep the coordinator available
through cleanup. Back up its database/WAL and the node stores. Deleting a namespace
also deletes its PVC objects; do not treat StatefulSet claim retention as protection
against namespace deletion. CRDs are cluster-scoped and shared by installations;
remove them only after all installations and their resources have been reconciled.

Coordinator updates use StatefulSet OnDelete so an image edit does not immediately
replace the single writer. Plan downtime before deleting its Pod to activate an
update; an extended outage fences workloads. Controller updates use Recreate and
the same UID idempotency protocol. High availability is Phase 11.

## Validation

```bash
python3 -m unittest discover -s tests -q

# Dedicated disposable kind cluster, never an existing production context.
docker build -f deploy/kubernetes/Dockerfile -t execsnap:phase10 .
export KUBECONFIG=/tmp/execsnap-phase10.kubeconfig
kind create cluster --name execsnap-phase10 --image kindest/node:v1.35.0 --kubeconfig "$KUBECONFIG"
kind load docker-image execsnap:phase10 --name execsnap-phase10
python3 tests/linux_kubernetes_smoke.py --context kind-execsnap-phase10

# Root, CRIU and util-linux on the Linux host for native workload acceptance:
sudo -E python3 tests/linux_kubernetes_smoke.py --context kind-execsnap-phase10 --native

kind delete cluster --name execsnap-phase10
```

The smoke harness permits only dedicated kind-execsnap-* contexts, creates a unique
namespace and test PKI, and retains a printed diagnostic directory. Default mode
uses simulated node reports and makes no native execution claim. Native mode
restores real host workloads through the Kubernetes-managed coordinator and
controller; it does not checkpoint the kind node or any Kubernetes Pod. See
VALIDATION.md for observed environments/results and remaining boundaries.

The standalone Phase 3 acceptance remains deferred. High availability and further
production hardening remain later phases.
