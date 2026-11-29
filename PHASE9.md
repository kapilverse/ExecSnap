# Phase 9 distributed rollback and branching

Phase 9 restores a committed Phase 8 checkpoint set as a group of fresh independent
executions. It uses the existing single SQLite coordinator, node agents and
lease-fenced Linux supervisors. Every member restores into private namespaces
and a private filesystem copy, initially paused. A durable global decision
authorizes execution only after all members acknowledge preparation.

## Supported profile and prerequisites

Use the same project version on the coordinator and every agent. Agents advertise
`paused-group-restore-v1`; nodes without that capability never receive recovery
jobs. Existing databases acquire the additive tables and node capability column
automatically. Existing job/checkpoint APIs remain available.

Recovery requires a **committed and fully released** Phase 8 checkpoint set using
the `isolated-frozen-barrier` profile. New group captures include a compatibility
profile and execution identity bound to each artifact. Older manifests without
those identities remain readable and retained, but cannot be restored as a group;
capture a new checkpoint set. The implementation never guesses missing profiles.

The workload restrictions of PHASE8.md and PHASE6.md apply: isolated single-process,
single-thread x86-64 Linux workloads, supported CRIU images, private application
data, stable executable/library dependencies, and no sockets, pipes, open file
descriptors other than /dev/null, or writable/anonymous shared mappings. Capturing
the compatibility profile also rejects mapped dependencies whose host paths and
inodes do not match. External writers must remain quiescent. External services,
message channels and databases are not transactionally rewound.

Each member is restored on its checkpoint's recorded node, from that node's retained
snapshot. There is no automatic artifact transfer or alternate-node placement in
this phase. Preserve participant stores and pins together with the coordinator
database. The original canonical application directory must still exist; restore
binds an independent data copy over that path in the private mount namespace.

## Branch a checkpoint set

Start the coordinator and agents using PHASE7.md, and create a set using PHASE8.md.
Each participant node needs enough spare capacity for its additional branch members.
For example, one live original plus one branch on a node requires capacity two.

```bash
python3 execsnap.py cluster-branch "$CHECKPOINT_ID" experiment-001 \
  --key experiment-001 --timeout 120 \
  --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token
```

The response contains the recovery ID, checkpoint manifest hash and member lineage:
source job, replacement job, node, snapshot, execution identity, run, session and
fencing token. Run names are generated from the unique recovery ID. The originals
continue running. Distinct branch names/keys create independent copies; repeating
the same key and request returns the same operation, including after a restart or
failure. Changed requests under an existing key are rejected. Failed attempts
require a fresh operation name/key for a new execution attempt.

## Roll back the original participants

```bash
python3 execsnap.py cluster-rollback "$CHECKPOINT_ID" rollback-001 \
  --key rollback-001 --timeout 120 \
  --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token
```

Rollback requests cancellation of the **original jobs recorded in the manifest**.
It waits for every original to reach a terminal state before assigning any
replacement. Unknown or offline ownership is never treated as proof of a stopped
source. Supervisors tear down their namespaces when their execution lease is
revoked. The coordinator then reserves all replacement placements in one transaction.

Rollback creates new jobs and run names; it never reopens an old execution
generation. Unrelated branch groups are unaffected. A second active rollback of
the same source jobs is rejected. To roll back a newer generation, checkpoint
those current jobs as a new Phase 8 set and roll back that set.

Rollback is a stop-and-replace operation: after source cancellation begins, an
abort does not automatically resume originals or reconstruct their later state.
Inspect the original jobs and recovery operation separately if startup fails.

## Inspect, cancel and reconcile

```bash
python3 execsnap.py cluster-recoveries \
  --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token
python3 execsnap.py cluster-recovery-status "$RECOVERY_ID" \
  --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token
python3 execsnap.py cluster-recovery-cancel "$RECOVERY_ID" \
  --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token
```

Recovery states are:

| State | Meaning |
| --- | --- |
| fencing | Waiting for all original jobs to stop (rollback only) |
| staging | Waiting for every local snapshot, capable online node and sufficient capacity |
| preparing | All placements reserved; restoring members paused |
| releasing | Durable commit recorded; release authorized for every prepared member |
| running | Every member reported resumed execution |
| stopping | Cancellation/failure detected; replacement cleanup or ownership reconciliation remains |
| aborted | An operation without a commit has finished replacement cleanup |
| failed | A committed operation has finished replacement cleanup after cancellation/failure |
| completed | All members completed normally after the group reached running |

The startup timeout is 5–3600 seconds and covers source fencing, staging,
preparation and release. It stops applying after the group reaches running.
Disable/drain status and catalog/capacity constraints prevent admission; inspect
`cluster-nodes` for online state, capabilities, catalog and occupied slots.
Catalog refresh is asynchronous, so a newly captured set may remain staging
until its snapshots have been verified and advertised.

Cancel requests are durable and repeat-safe. A commit decision remains recorded
after cancellation. Held jobs cancel immediately; active members retain their
ownership until a node confirms shutdown or an operator independently verifies
they are stopped and uses the existing `cluster-fence --confirmed-stopped` command
from PHASE7.md. Never use that confirmation as a substitute for stopping a process.

## Failure guarantees and limits

- Admission and job/lineage creation are transactional. Missing artifacts or
  capacity on one node cannot produce a partially assigned group.
- Each prepared acknowledgement follows a stopped CRIU restore, runtime identity
  validation, and the supervisor's readiness handshake. Before global commit,
  no release file is written and no member is resumed.
- Release files contain the assigned execution's fencing token. Supervisors
  require a matching token and a valid same-boot lease before resuming.
- A restore failure before commit cancels peers while they are still paused.
  A coordinator restart preserves preparation and the release decision. An
  agent restart uses its durable task/runtime records; ambiguous launches retain
  ownership until reconciliation. An agent outage expires supervisor leases.
- After commit, release is asynchronous across machines, not simultaneous. A
  participant failure cancels surviving members, but some may already have run.
  There is no atomic rollback of external side effects and no network-channel
  replay. A short-lived member that completes before the entire group reaches
  running is conservatively stopped by the startup timeout if it prevents the
  startup barrier from completing.
- Recovery does not release checkpoint retention pins. Original immutable
  manifests and snapshots remain available for another branch or rollback.
- This is a single-coordinator implementation. Kubernetes request/deployment
  integration is described in PHASE10.md. High availability and general production
  hardening remain later phases.

## Reproduce validation

```bash
python3 -m unittest discover -s tests -q

# Root on a CRIU-capable Linux host; two separate agents and stores.
sudo python3 tests/linux_coordination_smoke.py --recovery-test

# From one of two prepared Linux machines, with this version on both.
sudo python3 tests/linux_coordination_smoke.py --recovery-test \
  --remote-node root@destination --remote-project /opt/execsnap

# Existing Phase 7/8 native regression.
sudo python3 tests/linux_coordination_smoke.py --checkpoint-test
```

The recovery acceptance uses disposable stores, preserves diagnostic logs, and
verifies branching with private data/namespaces, all-prepared release, coordinator
restart with one member paused, a missing-reference restore failure without peer
release, and rollback after confirmed original shutdown. It temporarily moves one
reference in the disposable destination store for failure injection and restores
it afterward. See VALIDATION.md for environments and observed results.

The standalone Phase 3 native acceptance remains deferred at the user's request.
