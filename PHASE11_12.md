# Replicated coordinator and production acceptance

## Implementation status

An opt-in, bounded etcd-backed coordinator is implemented. The existing SQLite
mode remains the default when `--database` is supplied. This is an experimental
small-cluster backend, not a completed production HA certification.

The entire coordinator database is one versioned etcd value. An HTTP operation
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
containing the token obtained from etcd's authentication API (the existing token
loader requires at least 32 characters; use a JWT token configuration). Client
TLS certificates protect transport access; do not assume certificate CN-based
gRPC identity authentication works through the JSON gateway. Token refresh is
currently an operator-managed restart and must be included in deployment tests.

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
  --max-connections 128
```

Certificates must cover their configured endpoint hostnames/IPs. Use `/readyz`
for ingress checks. Missing authority, unknown state format and quorum loss
fail closed. Never bootstrap a replacement cluster to bypass an outage.

## Limits and remaining acceptance

The published state is capped at 768 KiB, including its format header. There is
no compression or unlimited event history claim. Exceeding capacity returns
503 without publication. Every operation copies and republishes the database;
this favors simple atomicity over throughput. Concurrent operations may return
503 on revision conflict. This backend is unsuitable for large or busy clusters
until a finer-grained transactional representation is implemented and measured.

SQLite-to-etcd migration is not implemented. Do not silently replace an existing
SQLite deployment with a new empty replicated cluster. Online mixed-version
upgrades and automatic backup rollback are not supported. Recover etcd through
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
python3 tests/storage_stress.py --workers 8 --rounds 100
```

The HA smoke requires `etcd` and `etcdctl` on PATH. It launches and removes three
disposable local etcd processes, kills the elected leader, verifies committed
state/idempotency through a surviving member, then removes quorum and verifies
refusal. It also checks rejection of a stale revision. This is not a test on
three independent physical machines, a partition test, or native CRIU testing.

Before marking Phases 11 and 12 complete, require independent-host partition
tests, paused-process and rejoining-member tests, in-flight native recovery
failover, TLS/auth deployment tests, representative load/soak and capacity
measurements, backup restore drills, upgrade/migration support, dependency and
security review, and alert/runbook exercises. Docker remains excluded.

Design references: [etcd API guarantees](https://etcd.io/docs/v3.6/learning/api_guarantees/)
and [JSON gateway transactions](https://etcd.io/docs/v3.6/dev-guide/api_grpc_gateway/).
