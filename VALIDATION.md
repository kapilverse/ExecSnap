# Native validation of phases 4–6

## Additional native branch and coordinator backup checks — 30 November 2026

`sudo python3 tests/linux_independent_smoke.py` passed with native CRIU in Ubuntu
WSL2 on kernel 6.18.58.1-microsoft-standard-WSL2. Diagnostics were printed at
`/tmp/execsnap-phase3-zqr35amd`. This is evidence for that WSL2 environment, not
the user's separate dual-boot Linux installation.

`python3 -m unittest discover -s tests -p test_coordinator_backup.py -q` passed
two tests on Windows and WSL2 Linux. They cover committed coordinator state and
identity in an online SQLite backup, refusal to overwrite, and rejection/cleanup
of an invalid database. This does not establish high availability or disaster
recovery acceptance; independent-node failover and broader hardening remain.

These results were obtained on 29 November 2026 against the original project directory. The changes were tested in place.

## Regression suite

```bash
python -m unittest discover -s tests
# Linux equivalent
python3 -m unittest discover -s tests
```

Windows Python 3.10 ran 87 tests, with 82 passing and five platform-dependent skips. Ubuntu 24.04 under WSL2, Python 3.12, ran 87 tests, with 86 passing and one skip.

The regression suite checks legacy delta compatibility, shared-block corruption, backup and reconstruction, garbage-collection retention, concurrent CLI serialization, container checkpoint placement and host configuration comparison, migration compatibility rejection, failed source capture records, source PID reuse and unsafe transfer members.

## Phase 4 native execution

```bash
sudo python3 tests/linux_incremental_smoke.py
```

Passed using upstream CRIU 4.2 on WSL2 kernel 6.18.58.1-microsoft-standard-WSL2. The test captured a live memory worker through multiple pre-copy rounds, captured a subsequent delta, repacked two archives into shared store blocks, verified reuse, reconstructed a full revision and restored its preserved memory token and progressing counter.

Version 4 thin archives depend on the blocks directory in their store. Backups include this directory. Repack without --shared-blocks to make a portable version 3 delta. Whole-snapshot migration export is self-contained after expanding a delta into a full revision.

## Phase 5 native execution

```bash
sudo python3 tests/linux_process_tree_smoke.py
sudo python3 tests/linux_threads_smoke.py
sudo EXECSNAP_DOCKER_HOST=unix:///run/execsnap-docker27.sock   PATH=/var/tmp/execsnap-docker27:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin   python3 tests/linux_container_smoke.py --image python:3.12-slim
```

All passed on the WSL2 host with CRIU 4.2.

- The process-tree test restored three generations, their memory tokens, process relationships and queued pipe data.
- The thread test restored all worker counters and their memory token.
- The container test restored a parent and child process with preserved tokens and filesystem reports, then captured a descendant revision and verified lineage and the store.

The successful container environment used Docker Engine 27.5.1, containerd 2.2.1, runc 1.2.4, overlay2 and an isolated experimental local daemon. The Python image digest was sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016.

A Docker 29.1.3/containerd 2.2.1/runc 1.3.4 environment failed container restore while binding /proc/0/ns/net. The tested profile uses the successful versions above. ExecSnap now uses Docker's default per-container restore directory, after verifying a private copy, because Docker rejects custom restore directories.

## Phase 6 native execution across hosts

```bash
# On a source Linux host with the same project installed on the SSH destination.
sudo python3 tests/linux_migration_smoke.py   --destination root@destination --remote-project /opt/execsnap
```

Passed over SSH/SCP between two separately booted QEMU/KVM Ubuntu 24.04 guests. Both used kernel 6.8.0-147-generic and CRIU 4.2. Each guest had its own writable disk, kernel and boot identity. The guests ran on one physical WSL2 machine.

The test checked the source stopped state, transferred and verified a checkpoint, retried import and restore, issued a fresh challenge to the restored workload and verified the response using its preserved in-memory token. It then stopped the destination and used the recorded source identity to resume the source. The harness rejects a destination with the source's boot identity for the cross-host test.

A separate local-store native migration test also passed.

Source fencing is operator-controlled. External process managers and host reboot require operational coordination. CPU/kernel/runtime compatibility and workload restrictions are listed in PHASE6.md. These tests establish the documented profiles. Other machines and workloads require acceptance on their target environments.

## Environment changes and cleanup

CRIU 4.2 was built from upstream tag v4.2, commit 3c7d4fa013297b431da48eff821db7f2e8b90c27. Its binary and criu-ns wrapper were installed under /usr/local/bin in the Ubuntu WSL distribution. Build dependencies and Docker packages were installed there for validation. The successful Docker 27 binaries and disposable VM disks are under /var/tmp.

Test containers were removed by the acceptance harness. The test daemons and VMs were stopped after validation. Diagnostic stores and logs remain outside the repository. No project release archive was produced during this work.

The standalone Phase 3 acceptance test remains deferred.


## Phase 7 multi-node coordination

The coordinator/agent implementation passed the native coordination acceptance test with CRIU 4.2. The final cross-host run used two QEMU/KVM Ubuntu 24.04 guests with kernel 6.8.0-147-generic, separate boot identities and writable disks on one physical host. The coordinator and node-a ran on the source guest. Node-b communicated through an SSH tunnel from the second guest.

```bash
sudo python3 tests/linux_coordination_smoke.py
# On the source of two prepared Linux hosts, with the project on both.
sudo python3 tests/linux_coordination_smoke.py   --remote-node root@destination --remote-project /opt/execsnap
```

The native tests verified three separately owned restored executions with preserved memory, independent cancellation, agent-loss fencing, same-boot agent restart, coordinator restart and coordinator-outage fencing. Unknown ownership stayed reserved until reconciliation. Cancellation, normal exit and lease expiry have distinct terminal outcomes. The cross-host run exposed and verified a fix for loopback initialization during a fresh CRIU kernel probe.

Portable tests cover concurrent scheduling claims, idempotent requests, placement/capacity checks, stale and foreign ownership reports, explicit fencing confirmation, coordinator identity persistence, token scoping, CLI enrollment/submission/cancellation, and supervisor lease/outcome failure handling. See PHASE7.md for operational commands and scope.

The native tests used separate local diagnostic stores. Test workloads and agents were stopped, and the disposable VMs were shut down after the run. The Phase 3 standalone acceptance test remains deferred.

The final Phase 7 regression suite ran 108 tests per platform. Windows passed 103 with five platform-dependent skips. WSL2 Linux passed 107 with one skip. No test failures remained. The agent tests also verified that a slow catalog scan leaves heartbeats responsive, changed checkpoint identities are rejected before launch, and lease expiry tears down the namespace even when recording diagnostics fails.


## Phase 8 consistent checkpoint sets

Native acceptance passed on two local agents and across two QEMU/KVM Ubuntu 24.04 guests over SSH. The guests used CRIU 4.2 and kernel 6.8.0-147-generic, with separate boot identities and writable disks on one physical machine.

```bash
sudo python3 tests/linux_coordination_smoke.py --checkpoint-test
sudo python3 tests/linux_coordination_smoke.py --checkpoint-test   --remote-node root@destination --remote-project /opt/execsnap
```

The native tests verified a complete group manifest, participant image/filesystem identities, captured state and retention pins, workload progress after release, rejection of an unsupported pipe, and healthy-participant recovery after that abort. They also restarted the coordinator while one participant was frozen and completed the same durable barrier after recovery. The Phase 7 agent-loss and coordinator-outage tests passed within the same runs.

The consistency profile is the isolated single-process workload profile described in PHASE8.md. Communication channels and shared external state are rejected or require the documented external-writer quiescence. Coordinated group restore remains Phase 9.

Regression coverage includes concurrent barrier ownership, idempotent requests, deadlines, partial preparation, stale reports, cancellation, immutable committed decisions, missing participant records, late capture rejection, release acknowledgement races, manifest-only-after-commit CLI behavior, and checkpoint pin backup/restore.

The final Phase 8 suite ran 128 tests per platform. Windows passed 123 with five platform-dependent skips. WSL2 Linux passed 127 with one skip. No test failures remained. Compilation and git diff whitespace checks passed. The test agents and disposable VMs were stopped after validation; no release archive was created.

## Additional Phase 1 workload validation — 2026-11-29

The following native CRIU 4.2 tests passed as root in Ubuntu 24.04 on WSL2,
kernel 6.18.58.1-microsoft-standard-WSL2:

```bash
sudo python3 tests/linux_smoke.py
sudo python3 tests/linux_threads_smoke.py
sudo python3 tests/linux_process_tree_smoke.py
sudo python3 tests/linux_open_file_smoke.py
sudo python3 tests/linux_tcp_smoke.py
```

Verified preserved memory and counter rewind/progress, all thread counters,
three generations with ancestry and queued pipe data, open-file read offset and
contents, and a listener restored on its original loopback port. An established
TCP connection was rejected by the default checkpoint command without publishing
a reference; the original connection remained usable. This establishes these
specific workloads only, not arbitrary databases, devices or network sessions.
The standalone Phase 3 independent-branch acceptance remains deferred.

## Additional Phase 4 performance measurements — 2026-11-29

The delta scanner compares 64 KiB windows and skips equal regions, then falls
back to the original block loop after a densely changed window. Archive versions
and pack/range layout are unchanged. Regression tests compare output against the
original algorithm for empty, unchanged, sparse, extended, truncated and fully
rewritten data at both 4 KiB and 64 KiB block sizes.

```bash
python tests/benchmark_windows.py
python -m unittest discover -s tests -q
```

Five paired samples of a 64 MiB in-memory input, reporting median scan times:

| Platform | Input | Original ms | Optimized ms |
| --- | --- | ---: | ---: |
| Windows / Python 3.10 | unchanged | 12.04 | 7.41 |
| Windows / Python 3.10 | sparse (4 KiB changed) | 17.04 | 10.03 |
| Windows / Python 3.10 | fully rewritten | 74.90 | 77.26 |
| WSL2 / Python 3.12 | unchanged | 12.45 | 7.91 |
| WSL2 / Python 3.12 | sparse (4 KiB changed) | 17.97 | 11.29 |
| WSL2 / Python 3.12 | fully rewritten | 35.62 | 32.32 |

These measure scanner overhead, not end-to-end checkpoint latency or disk
throughput. Full rewrites showed mixed results; no universal speedup is claimed.
Windows full-rewrite median was approximately 3% slower in this run.

## Additional Phase 2 storage stress — 2026-11-29

```bash
python tests/storage_stress.py --workers 8 --rounds 100
python -m unittest discover -s tests -q
```

Both Windows and WSL2 passed eight concurrent processes publishing 800 unique
references and making 800 contested-name attempts. The final audit verified all
801 references and the shared 1 MiB object, with no leaked staging files. This
exposed a Windows lock timeout under sustained contention. The implementation
now retries only expected contention errors, matching the blocking behavior of
the Linux lock; other lock failures still propagate.

The regression suite additionally passed 100 alternating injected ENOSPC/EIO
failures during reference fsync. Each attempt left the previously acknowledged
reference unchanged, published no failed reference, cleaned staging, and allowed
a successful publication after recovery. These are injected failures, not actual
disk exhaustion or power loss. The concurrency workload exercises reference
publication and duplicate conflicts, not the entire backup/GC/checkpoint mix.

The suite contains 131 tests: Windows passed 126 with five skips; Linux passed
130 with one skip. These bounded checks do not establish production readiness.
Long-duration soak testing, actual filesystem exhaustion, crash/power-cut runs,
larger stores and target deployment acceptance remain additional work. The
existing tests/linux_storage_vm.sh provides a separate power-cut harness; it was
not rerun in this validation session. Original project files were updated;
no release archive was created.

## Phase 9 distributed rollback and branching — 2026-11-29

Phase 9 passed native acceptance on two local agents in Ubuntu 24.04/WSL2 with
kernel 6.18.58.1-microsoft-standard-WSL2 and CRIU 4.2. It also passed across two
separately booted QEMU/KVM Ubuntu 24.04 guests using kernel 6.8.0-147-generic and
CRIU 4.2. The guests had distinct boot identities and writable disks, on one
physical host; this was not a test across two physical machines.

```bash
sudo python3 tests/linux_coordination_smoke.py --recovery-test
sudo python3 tests/linux_coordination_smoke.py --recovery-test \
  --remote-node root@destination --remote-project /opt/execsnap
sudo python3 tests/linux_coordination_smoke.py --checkpoint-test
python3 -m unittest discover -s tests -q
```

Observed native results:

- A committed checkpoint set produced independent branch jobs with preserved
  memory tokens, counter rewind/progress, private data paths and PID namespaces.
  Originals continued running independently.
- With one agent paused, the other replacement stayed stopped, its copied state
  matched the captured filesystem state, and no release file existed. Restarting
  the coordinator preserved preparation; resuming the agent completed the barrier.
- Removing one disposable destination reference after placement caused restore
  failure. The prepared peer was fenced without a release gate. Restoring the
  reference allowed a subsequent rollback operation.
- Rollback waited for original-job cancellation before replacement startup.
  Group cancellation waited for replacement shutdown and retained the commit
  decision and lineage.
- The existing Phase 7/8 native regression passed group capture, unsupported-IPC
  abort recovery, a partially frozen coordinator restart, independent cancellation,
  agent-loss fencing and coordinator-outage fencing.

The failure-injection run exposed two agent reconciliation gaps: a locally
observed preflight launcher exit without a runtime reservation, and a prepared
runtime's durable shutdown outcome. Both now reconcile safely; an interrupted
launch that the agent did not observe remains unknown and retains ownership.
New regression tests cover those cases and the persisted supervisor handshake.

Portable coverage additionally checks transactional source cancellation and member
creation, all-or-nothing capacity/catalog admission, concurrent idempotent requests,
lineage, timeouts, partial restore failure, cancellation after commit, expired node
ownership, missing member records, legacy manifests without execution identities,
capability downgrade, stale gate tokens, expired leases, HTTP/CLI behavior and node
credential scope. The final suite ran 154 tests per platform: Windows passed 149
with five skips; WSL2 Linux passed 153 with one skip. No failures remained.
Compilation and git diff whitespace checks passed.

The final cross-host diagnostic directory was /tmp/execsnap-cluster-1trn165q on
the test guests. The passing local recovery diagnostic directory was
/tmp/execsnap-cluster-kovsf_ao; the Phase 7/8 regression used
/tmp/execsnap-cluster-je5pbbb6. Test agents/workloads were stopped and disposable
VMs were shut down after validation. Original source files were updated directly;
no release archive was produced.

The supported recovery profile and exact administrative commands are in PHASE9.md.
Recovery uses recorded nodes and retained local snapshots, not automatic
cross-node artifact transfer. Release after commit is asynchronous, and subsequent
failure cannot undo external side effects. Older Phase 8 sets need a new capture
to obtain recovery compatibility identities. Kubernetes integration, high
availability and production hardening remain later phases. The standalone
Phase 3 native acceptance remains deferred.

## Phase 10 Kubernetes integration — 2026-11-29

The Kubernetes acceptance passed on a disposable kind 0.33.0 cluster using
Kubernetes/kubectl 1.35.0 and Docker Engine 29.1.3 in Ubuntu 24.04/WSL2. The
single kind control-plane node, coordinator and controller used real Kubernetes
API admission, RBAC, projected credentials, TLS, a provisioned PVC and status
subresources. The control-plane image runs as UID/GID 10001 with a read-only
root filesystem and no added capabilities.

```bash
docker build -f deploy/kubernetes/Dockerfile -t execsnap:phase10 .
export KUBECONFIG=/var/tmp/execsnap-phase10.kubeconfig
kind create cluster --name execsnap-phase10 --image kindest/node:v1.35.0 --kubeconfig "$KUBECONFIG"
kind load docker-image execsnap:phase10 --name execsnap-phase10
python3 tests/linux_kubernetes_smoke.py --context kind-execsnap-phase10
sudo -E python3 tests/linux_kubernetes_smoke.py --context kind-execsnap-phase10 --native
python3 -m unittest discover -s tests -q
kind delete cluster --name execsnap-phase10
```

The default smoke uses simulated node reports and explicitly records that it did
not execute CRIU. Native mode also passed, using two real host Linux agents with
CRIU 4.2 on kernel 6.18.58.1-microsoft-standard-WSL2. Both native agents ran on the
same WSL2 host outside the Kubernetes Pods. The final native diagnostic directory
was /tmp/execsnap-kubernetes-pm7kp1i4. The final simulated run used
/tmp/execsnap-kubernetes-l1wdhzum.

Observed results:

- Execution CRs started real native workloads through the TLS coordinator and
  preserved the source's in-memory token.
- Checkpoint CRs captured and released a committed native group. Recovery CRs
  branched and rolled back that group with independent PID namespaces and
  private workspaces; the restored token and subsequent progress were verified.
- Controller Pod replacement retained UID-based operation identity without
  duplicate jobs. Kubernetes rejected immutable-spec edits.
- Deleting a recovery CR retained its finalizer while a native agent was paused.
  Cleanup finished only after that agent resumed and confirmed shutdown. The
  originals continued during branch cleanup and were cancelled for rollback.
- Deleting a committed checkpoint CR retained its native coordinator manifest.
- API clients rejected an untrusted certificate and invalid bearer token. A TCP
  client that did not send its TLS handshake did not prevent other API requests;
  TLS handshakes run in request workers rather than blocking the accept loop.

Live admission exposed and corrected a CRD schema issue: the executions array now
uses Kubernetes set-list semantics instead of the unsupported uniqueItems flag.
The tests also handle the coordinator's deliberate StatefulSet OnDelete strategy
by waiting for Pod readiness instead of using RollingUpdate rollout status.

Portable tests cover durable intent before external mutation, lost create
responses, controller/coordinator identity handling, deletion before creation,
unknown ownership and finalizer retention, UID/resourceVersion preconditions,
unrelated finalizers, immutable specs, pinned reference IDs, committed-manifest
retention, request-lookup credential scope, projected token rotation, manifest
security/storage settings and Kubernetes set-order semantics.

The final regression suite ran 171 tests per platform: Windows passed 166 with
five skips; WSL2 Linux passed 170 with one skip. No failures remained. Manifest
rendering, container build, Python compilation and git diff whitespace checks
passed. The native agents and test workloads were stopped, custom-resource
cleanup completed, and the disposable kind cluster was deleted after validation.
No project release archive was created.

This validates the documented ExecSnap custom-resource interface and native host
agent profile. It does not establish arbitrary Kubernetes Pod/container checkpoint
support, automatic native host provisioning, multi-tenant isolation, multi-worker
Kubernetes acceptance or coordinator high availability. See PHASE10.md for exact
setup commands, uninstall order, retained artifacts and limits. Phase 11 high
availability and Phase 12 production hardening remain. The standalone Phase 3
acceptance is still deferred.
