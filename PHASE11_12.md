# Replicated coordinator and production acceptance

## Implementation status

An opt-in, bounded etcd-backed coordinator is implemented. The existing SQLite
mode remains the default when `--database` is supplied. Implementation and local
acceptance results for this small-cluster profile are recorded in
[PHASE11_12_RESULTS.md](PHASE11_12_RESULTS.md). This is not a blanket production
HA certification.

The coordinator database is stored as immutable SHA-256-addressed 256 KiB chunks
with an atomically published versioned manifest. An HTTP operation
reads it linearly, evaluates the existing scheduling/checkpoint/recovery logic
in a private temporary database, and atomically compares the original etcd
revision before publication. Only then does the API return success. Stale
computations return HTTP 503. There is no local-authority fallback. An ambiguous
write timeout must be reconciled with the existing request-key lookup API.

Multiple API replicas may operate concurrently. etcd elects its own Raft leader;
there is no independent API leader lease that could permit stale SQLite writes.
Agent execution fences and conservative unresolved ownership remain unchanged.
Agent lease deadlines are measured from the start of their heartbeat request.

## Deployment commands

Provision three etcd voting members on three independent machines, with peer
TLS, authenticated client access and storage monitoring. Use the official
[etcd deployment documentation](https://etcd.io/docs/v3.6/op-guide/clustering/).
Do not expose unauthenticated etcd to a network. Protect the state key with
etcd authorization. Configure all API replicas with the same administrator token,
state key and lease duration; use each machine's local etcd member endpoint.

For etcd authentication, supply `--etcd-token-file /etc/execsnap/etcd.token`
containing the token obtained from etcd's authentication API. Simple and JWT
tokens are supported. The file must be a protected regular file, not a symlink;
it is reread for every RPC, so replace it atomically to rotate credentials
without a replica restart. Arrange token renewal before expiry; expired tokens
fail closed. Client TLS certificates for JSON gateway access must have an empty
Common Name; use the token for role authorization. Peer/server certificates
still require appropriate identities and SANs. The gateway rejects CN-bearing
client certificates when authentication is enabled.

Bootstrap a NEW cluster exactly once (this exits without serving):

```bash
python3 coordinator_api.py --etcd-endpoint https://127.0.0.1:2379 \
  --etcd-ca /etc/execsnap/etcd-ca.pem --etcd-cert /etc/execsnap/etcd-client.pem \
  --etcd-private-key /etc/execsnap/etcd-client.key \
  --token-file /etc/execsnap/admin.token --bootstrap-etcd
```

Start each API replica behind an ingress with health checking:

```bash
python3 coordinator_api.py --etcd-endpoint https://127.0.0.1:2379 \
  --etcd-ca /etc/execsnap/etcd-ca.pem --etcd-cert /etc/execsnap/etcd-client.pem \
  --etcd-private-key /etc/execsnap/etcd-client.key \
  --token-file /etc/execsnap/admin.token --host 0.0.0.0 --port 8790 \
  --tls-cert /etc/execsnap/server.pem --tls-key /etc/execsnap/server.key \
  --max-connections 8
```

Certificates must cover their configured endpoint hostnames/IPs. Use `/readyz`
for ingress checks. Missing authority, unknown state format and quorum loss
fail closed. Never bootstrap a replacement cluster to bypass an outage.

## Limits and remaining acceptance

The published state is capped at 32 MiB, including its format header. Chunk
uploads are deduplicated; the head revision comparison is the commit point.
Missing or corrupt chunks fail closed. Crashes during upload leave unreachable
chunks, never a partially published database. There is no automatic chunk
deletion: monitor etcd quota and compact/defragment etcd using its supported
procedures (compaction does not remove live orphan keys). For reclaiming keys,
export quiescent state and import into a fresh authority during maintenance.
Do not delete chunks from a running cluster.

Exceeding the state cap returns 503 without publication. Every operation still
copies the database; this favors simple atomicity over throughput. Concurrent
operations may return 503 on revision conflict. The replicated mode defaults
to eight workers to bound memory use. This is a bounded small-cluster profile,
not an unlimited throughput or storage claim.

SQLite migration and replicated backup export are implemented:

```bash
# Stop all coordinator replicas first; drain jobs and release barriers.
python3 replicated_admin.py import /secure/control.db --endpoint https://127.0.0.1:2379 \
  --ca /etc/execsnap/etcd-ca.pem --cert /etc/execsnap/etcd-client.pem \
  --private-key /etc/execsnap/etcd-client.key --confirm-coordinators-stopped
python3 replicated_admin.py export /secure/control-backup.db --endpoint https://127.0.0.1:2379 \
  --ca /etc/execsnap/etcd-ca.pem --cert /etc/execsnap/etcd-client.pem \
  --private-key /etc/execsnap/etcd-client.key
```

Add `--token-file` when etcd authentication is enabled. Import preserves cluster
identity, lineage and request keys, requires an empty authority, and rejects
active/unresolved jobs or barriers. Export is an online point-in-time backup
and refuses to overwrite destinations. Backups containing active ownership
cannot be imported by this conservative tool; keep quiescent recovery points.
Never falsify job states to bypass this restriction.

Do not silently replace an existing deployment with a new empty cluster.
Upgrades use a maintenance window: stop replicas, export a quiescent recovery
point, test the target version against a separate authority, then start all
replicas at the same version. Online mixed-version upgrades and automatic
backup rollback are not supported. Unknown envelope formats fail closed;
legacy single-value state is read and upgraded on the next successful commit.
Recover etcd through
its supported snapshot tooling, after stopping/fencing all agent executions and
API replicas; a restored old snapshot must not revive old execution authority.
See [operations](OPERATIONS.md) for node-store recovery requirements.

## Hardening added

Request-worker concurrency is bounded. Node credentials can be rotated through
administrator-authenticated `POST /v1/nodes/NODE/rotate-token`, JSON body
`{"token":"NEW_SECRET_AT_LEAST_32_CHARACTERS"}`. The previous token becomes
invalid at commit; the event history records rotation without the secret.
Coordinate agent credential replacement during maintenance; an interrupted
heartbeat must fail closed. Administrator token rotation currently requires a
coordinated restart of API replicas. Never log tokens in shell command history.

## Verification

```bash
python3 -m unittest discover -s tests -q
python3 tests/linux_ha_smoke.py
sudo python3 tests/linux_ha_vm.py --image /path/to/ubuntu.qcow2 --ssh-key /path/to/test-key
python3 tests/storage_stress.py --workers 8 --rounds 100
```

The HA smoke requires `etcd` and `etcdctl` on PATH. It launches and removes three
disposable local etcd processes, kills the elected leader, verifies committed
state/idempotency through a surviving member, then removes quorum and verifies
refusal. It also checks rejection of a stale revision. This is not a test on
three independent physical machines, a partition test, or native CRIU testing.

The VM harness boots three overlays with separate guest kernels and a private
network. It tests mutual TLS, disconnecting the leader's replication interface,
minority refusal, rejoin, process suspension and resumed catch-up. It requires
root, KVM, QEMU, iproute2, openssl and a prepared Ubuntu backing image accepting
the supplied SSH key. All guest writes are isolated in new overlays. Logs and
results remain under the printed `/var/tmp/execsnap-ha-vm-*` directory.

Monitor authenticated `GET /v1/status` for bounded job, checkpoint, recovery
and online-node counts, plus `/readyz`, etcd quota/alarms, and backup age. Alert
on unknown ownership and incomplete barriers; do not automatically clear them.

Native CRIU recovery during API restart with replicated authority, three-VM
partition/rejoin, TLS/token authorization and bounded stress results are recorded
in the results file. Days-long soak, the chosen production ingress and actual
deployment incident exercises are outside the tested local profile. Local VMs
share a physical failure domain. Docker remains excluded.

Design references: [etcd API guarantees](https://etcd.io/docs/v3.6/learning/api_guarantees/)
and [JSON gateway transactions](https://etcd.io/docs/v3.6/dev-guide/api_grpc_gateway/).
