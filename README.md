<div align="center">

#  ExecSnap

[![CRIU](https://img.shields.io/badge/CRIU-4.2%20%7C%204.2.1-blue?style=flat-square)](#validation-status--30-november-2026)
[![Platform](https://img.shields.io/badge/platform-Linux%20%7C%20Windows%20(portable)-informational?style=flat-square)](#tested-environments)
[![Orchestration](https://img.shields.io/badge/control%20plane-etcd%20HA%20%7C%20Kubernetes-teal?style=flat-square)](#high-availability-and-operations)
[![Status](https://img.shields.io/badge/status-validated%20profiles-success?style=flat-square)](#whats-next)

 **Checkpoint a running Linux process. Branch it. Restore it. Keep going.**

</div>

ExecSnap is a CRIU-powered Linux platform for capturing live process state and bringing it back later. It combines private execution branches, incremental storage, cross-host migration, coordinated checkpoint/recovery groups, and Kubernetes request integration.

Validated on Ubuntu 24.04 with **CRIU 4.2.1**, across AWS EC2 Ubuntu hosts with **CRIU 4.2**, and in a three-member local Linux HA environment. The portable suite also passes on Windows. Native checkpoint and restore require Linux.

## 🚀 What it does

- Saves a live process with its memory state intact.
- Restores that process later from the exact checkpoint.
- Creates independent branches from a shared baseline.
- Gives every branch its own writable application-data workspace.
- Stores snapshots by content hash and verifies them before restore.
- Creates compact incremental checkpoints for changed state.
- Runs as a hardened single-host service with backups, metrics, and a durable operation ledger.
- Coordinates isolated executions and consistent checkpoint/recovery groups across enrolled Linux nodes.
- Replicates coordinator state through a quorum-backed etcd authority with stale-write rejection and fail-closed quorum loss.
- Supports operator-triggered CPU, batch-file and HTTP-listener workload acceptance flows.
- Exposes execution, checkpoint and recovery requests as Kubernetes custom resources.

## 🔄 The idea

```mermaid
flowchart LR
    A["Running process"] --> B["Checkpoint"]
    B --> C["Baseline snapshot"]
    C --> D["Branch A"]
    C --> E["Branch B"]
    D --> F["Restore + private workspace"]
    E --> G["Restore + private workspace"]
```

One baseline can create many experiments. Each restored branch keeps the original memory state while writing to its own private data directory.

## 🧪 Validation status 

These results describe the supported Linux workload profile and the recorded acceptance runs.

### Tested environments

| Environment | Configuration |
| --- | --- |
| Native Ubuntu | Ubuntu 24.04, kernel `6.17.0-20-generic`, x86_64, Python 3.12.3, CRIU 4.2.1 built from source |
| Two AWS EC2 instances | Ubuntu 26.04.1, kernel `7.0.0-1018-aws`, Python 3.14.4, CRIU 4.2; matching `t3.micro` instances with Intel Xeon Platinum 8259CL CPUs in `us-east-1c` |
| Windows development checkout | Python 3.10; portable tests only |

### Results

| Test or workflow | Observed result |
| --- | --- |
| Full portable suite on Linux | 207 tests, `OK (skipped=2)` |
| Full portable suite on Windows | Portable suite passed with expected platform skips |
| Replicated coordinator focused suite | 14 tests, `OK` |
| Basic native checkpoint/restore | Memory token preserved, counter rewound, execution resumed, filesystem checkout preserved |
| Threads | All thread counters rewound and resumed; memory token preserved |
| Process tree | Three generations resumed with memory, ancestry and pipe data preserved |
| Open-file and standalone branch smoke tests | Reported passed during the manual test sequence |
| TCP | Listener restored on its original port; rejected connected dump preserved the existing session |
| Incremental checkpoint/restore | Native pre-copy, shared delta blocks, reconstruction and resumed memory passed; store audit returned no errors |
| Independent execution | Fixture backend passed; native CRIU pass reported during the manual test sequence |
| Writable workspaces | Independent branch writes, unchanged base, independent stop, second-generation restore and direct delta restore passed |
| Concurrent storage stress | 8 workers × 100 rounds: 800 acknowledged writes, 800 duplicate attempts, 801 verified references, `audit_ok: true` |
| Storage fault injection in QEMU | Interrupted commit, disk exhaustion (ENOSPC), and delta recovery before/after publication passed |
| Authenticated service API | Checkpoint, restore and verify passed using a temporary combined-role service |
| Cross-machine migration on EC2 | Memory challenge, repeat import/restore and source recovery passed over SSH to the second instance |
| Cross-host coordination on EC2 | Scheduling, independent cancellation, agent-loss fencing, restart and coordinator-outage fencing passed |
| Cross-host checkpoint groups on EC2 | Consistent group commit, immutable artifacts, retention pins, unsupported-IPC abort recovery and coordinator restart during a partially frozen barrier passed |
| Cross-host recovery groups on EC2 | Group branching, paused preparation, coordinator restart, partial-restore abort and fenced rollback passed |
| Kubernetes | Host-agent integration is implemented for the documented deployment scope |

The logged `coordinator_readiness_failed` / `sqlite3.DatabaseError: unavailable` traceback in the portable suite is an intentional mocked failure. The final unittest summary and exit code are the result.

The direct-delta workspace test recorded restore-to-first-fresh-write samples of **187.56, 195.01 and 205.67 ms**. These are workload-specific measurements from the recorded acceptance run.

The EC2 tests used two separate instances for migration and distributed coordination. The HA acceptance profile uses a three-member etcd authority with revision fencing, quorum-loss refusal and recovery.

### Fixes included from verification

- **`branch_runtime.py`:** catches release-wait errors and records `outcome.json` with reason `release_wait_failed` and exit code 70 before returning. The stopped workload is not resumed. This resolves the observed missing-outcome path that left group abort recovery unresolved.
- **`tests/test_branch_release_failure.py`:** checks that lease expiry and other release-wait errors produce an outcome without sending `SIGCONT` or waiting for a resumed workload. This regression test fails against the original implementation and passes with the fix.
- **`tests/linux_storage_vm.sh`:** packages `netfs`, `9pnet`, `9pnet_virtio` and `9p` into the test VM initramfs.
- **`tests/storage_vm_init.sh`:** loads those modules before mounting the shares and calls `sync` after seed copying and after the prepared workspace commit. These flushes establish durable test setup; they do not prove that every mutable workspace update is crash-durable without an explicit flush.
- **Coordinator HA:** added etcd-backed state replication, immutable state chunks, linearizable reads, compare-and-swap publication, token rotation, backup/import/export and fail-closed quorum handling.

## Production workload profile

The documented baseline targets Ubuntu 24.04, 3-5 agents, 2-4 workloads per agent, 4-16 GB per workload, operator-triggered checkpoints and recovery within ten minutes with approximately five to ten minutes of progress loss accepted.

Three workload examples are included:

- `examples/cpu_simulation.py` validates memory and execution progress.
- `examples/batch_worker.py` validates application files and duplicate-safe output checking.
- `examples/http_worker.py` validates a listening socket and post-restore requests.

Run the complete operator workflow from [PRODUCTION_WORKLOAD_ACCEPTANCE.md](PRODUCTION_WORKLOAD_ACCEPTANCE.md). The four-workload Linux runner performs two CPU and two batch workloads; its recorded WSL run completed checkpointing in 2.73 seconds, stopping in 1.11 seconds and restoring in 3.92 seconds.

## High availability and operations

The replicated coordinator stores state in a three-member etcd authority. Requests evaluate a private SQLite copy and publish only after an etcd revision compare succeeds. Stale replicas, corrupt chunks, invalid credentials and quorum loss fail closed. State is content-addressed in chunks with a 32 MiB coordinator-state limit. See [PHASE11_12.md](PHASE11_12.md), [PHASE11_12_RESULTS.md](PHASE11_12_RESULTS.md) and [OPERATIONS.md](OPERATIONS.md) for deployment, backup, restore, monitoring and incident procedures.

## ⚙️ Quick start

```bash
# Start a process in CRIU-compatible managed mode.
python3 execsnap.py run --checkpointable demo -- \
  python3 examples/memory_worker.py /tmp/state.json

# Capture its state.
python3 execsnap.py checkpoint-run demo base
python3 execsnap.py verify base

# Create a branch and restore it.
python3 execsnap.py branch base experiment
python3 execsnap.py restore experiment
```

## 🌿 Branch with private data

```bash
# Capture both process memory and an application data directory.
python3 execsnap.py checkpoint <PID> base --files /srv/my-app/data

# Prepare a private writable workspace and restore a branch into it.
python3 execsnap.py workspace base branch-a
python3 execsnap.py branch-run base branch-a --workspace branch-a
```

ExecSnap uses filesystem reflinks when the storage supports them. Otherwise, it creates a safe private copy. Either way, the source checkpoint remains untouched.

## Independent execution branches

On Linux, `stop NAME` checks the recorded workload identity and signals it through a PID file descriptor. Older managed-run records that contain only a PID require manual verification of the workload before stopping it.

Use `fork` to record ancestry and `start` to launch one execution from that reference. A start creates a fresh copy of the captured data, mounts it at the original path in a private mount namespace, and asks CRIU to restore the task stopped. The supervisor verifies the task and its resources before resuming it.

See [Phase 3 commands, workload requirements and verification](PHASE3.md).

**Latest validation.** The fixture test passed, and native CRIU acceptance was reported passed during the Ubuntu verification. The workspace smoke test additionally demonstrated independent native branches, private writes, preserved base state, independent stop and second-generation restore.

## Phases 4 and 5

The CLI supports direct incremental captures, version 3 delta payload deduplication, frozen process-tree manifests, process-tree restore and native Linux workload management. See [commands, supported scope, recovery and acceptance tests](PHASE4_5.md) and [VALIDATION.md](VALIDATION.md).

## 📦 Incremental checkpoints

```bash
# Save only the changed process and workspace state.
python3 execsnap.py checkpoint-branch branch-a release-2 --incremental

# Verify and restore it later.
python3 execsnap.py verify-delta release-2
python3 execsnap.py restore-delta release-2
```

You can inspect storage/performance trade-offs too:

```bash
python3 execsnap.py repack-delta release-2 release-2-packed
python3 execsnap.py benchmark-delta release-2 --compare release-2-packed --runs 6
```

## 🧠 Control plane

The service runs locally on the Linux host and keeps every operation in a SQLite ledger. Requests are serialized so CRIU and the snapshot store never receive overlapping mutations.

```text
Client → authenticated API → durable operation ledger → CRIU engine → snapshot store
```

Useful endpoints:

```text
GET  /healthz                 process health
GET  /readyz                  CRIU + store readiness
GET  /metrics                 Prometheus metrics
POST /v1/operations           checkpoint / restore / branch / verify / fsck
GET  /v1/operations/<id>      operation result
```

Mutating API calls support `Idempotency-Key`, so a retry cannot accidentally launch the same checkpoint or restore twice.

## 🛡️ Safety first

- Every checkpoint object is content-addressed and verified.
- `fsck` checks snapshot parent links for missing references and cycles, and verifies objects, filesystem snapshots, and delta archives. Offline backup runs this audit before creating an archive.
- Snapshot deletion and garbage collection are dry-run by default.
- The deletion preview lists each writable workspace that uses the snapshot as its base. Deletion is blocked while any workspace, branch, delta, execution-branch run, or checkpoint set depends on it.
- Backups carry a file-hash manifest; restore verifies it before publishing recovered data.
- Restore checks each member's native destination before writing. On Windows, archive names must also be valid Windows filenames.

```bash
# Inspect first. Add --apply only after reviewing the result.
python3 execsnap.py delete-snapshot obsolete-release
python3 execsnap.py gc
```

## 🖥️ Deploy on Linux

ExecSnap is designed for a dedicated Linux host or VM with CRIU installed.

```bash
sudo mkdir -p /opt/execsnap
sudo cp -a ~/execsnap/. /opt/execsnap/

sudo install -d -m 0750 /var/lib/execsnap /var/log/execsnap
sudo install -d -m 0700 /etc/execsnap
sudo sh -c 'umask 077; openssl rand -hex 32 > /etc/execsnap/api.token'

sudo cp /opt/execsnap/deploy/execsnap.service /opt/execsnap/deploy/execsnap-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now execsnap

# Run the complete host acceptance check.
sudo bash /opt/execsnap/deploy/validate_host.sh --full
```

The service binds to loopback only. If you need remote access, put it behind TLS and request limiting with [the Nginx template](deploy/nginx-execsnap.conf.example).

## 💾 Backups

```bash
# Create a verified offline backup.
sudo EXECSNAP_STORE=/var/lib/execsnap \
  python3 backup_store.py /srv/execsnap-backups/execsnap-$(date +%F).tar.gz

# Restore to a new location and verify it.
sudo python3 restore_backup.py /srv/execsnap-backups/execsnap-2026-11-21.tar.gz \
  /var/lib/execsnap-restored
sudo EXECSNAP_STORE=/var/lib/execsnap-restored python3 execsnap.py fsck
```

Daily offline backups are available through the included systemd timer. Full setup, recovery, monitoring, and incident guidance live in [deploy/OPERATIONS.md](deploy/OPERATIONS.md).

## 🧪 Run the tests

```bash
# Portable test suite.
python3 -m unittest discover -s tests -q

# Focused recovery and release-failure regression tests.
python3 -m unittest tests.test_branch_release_failure tests.test_distributed_recovery -v

# Real CRIU tests on a privileged Linux host.
sudo python3 tests/linux_smoke.py
sudo python3 tests/linux_threads_smoke.py
sudo python3 tests/linux_open_file_smoke.py
sudo python3 tests/linux_process_tree_smoke.py
sudo python3 tests/linux_tcp_smoke.py
sudo python3 tests/linux_branch_smoke.py
sudo python3 tests/linux_workspace_smoke.py --ready-runs 3
sudo python3 tests/linux_incremental_smoke.py
sudo python3 tests/linux_independent_smoke.py --fixture
sudo python3 tests/linux_independent_smoke.py

# Storage concurrency test.
python3 tests/storage_stress.py --workers 8 --rounds 100
```

On Windows, run the portable suite in PowerShell from the project root:

```powershell
python -m unittest discover -s tests -q
Write-Host "Test exit code: $LASTEXITCODE"
```

Platform-dependent tests may be skipped. Passing portable tests on Windows does not validate native CRIU or the Linux VM harness. The service smoke test requires a running service and its matching token; native tests require their documented host prerequisites.

To test power loss and disk exhaustion, run
`sudo bash tests/linux_storage_vm.sh /path/to/kernel /path/to/seed-store` on x86-64 Linux.
The seed store must contain a verified checkpoint named `base` with captured files.
The harness uses QEMU, static BusyBox with cpio, mkfs.ext4, modinfo and zstd.
The tested kernel has built-in virtio PCI, virtio block and ext4 support.
The current script packages the running host's `netfs`, `9pnet`, `9pnet_virtio`
and `9p` modules and expects `.ko.zst` compression. Supply the matching host
kernel; other compression formats or built-in 9p configurations need harness adaptation. It mounts the seed read-only, interrupts
a workspace commit on a new 128 MiB guest disk, and tests recovery from a full disk.
Two further power cuts interrupt delta repacking immediately before and after the
archive receives its final name. After reboot the test reconstructs each recovered
or retried archive and compares its memory image and filesystem hashes with the
committed revision. The printed temporary directory retains the disk and console logs.

The TCP test restores an idle loopback listener and connects a fresh client to its original port. It also checks that a rejected checkpoint of an established connection leaves the original session usable. The CRIU dump error during that check is expected.

## Cross-machine migration

Phase 6 now includes source fencing and recovery, compatibility admission, verified export/import, and repeat-safe destination startup. Native acceptance previously passed over SSH between two separate QEMU/KVM Linux guests and has now also passed between two AWS EC2 instances. See [Phase 6 commands and limits](PHASE6.md) and [validation results](VALIDATION.md).

For the verified two-host workflow, install the same project at `/opt/execsnap` on both Linux hosts, pass CRIU prerequisite checks on both, and configure noninteractive root SSH/SCP from the source to the destination. Replace `DESTINATION_PRIVATE_IP` below. The remote coordination tests also need the connectivity described in [PHASE7.md](PHASE7.md).

Run on the source host:

```bash
cd /opt/execsnap
sudo python3 tests/linux_migration_smoke.py \
  --destination root@DESTINATION_PRIVATE_IP \
  --remote-project /opt/execsnap

sudo python3 tests/linux_coordination_smoke.py \
  --remote-node root@DESTINATION_PRIVATE_IP \
  --remote-project /opt/execsnap

sudo python3 tests/linux_coordination_smoke.py \
  --checkpoint-test \
  --remote-node root@DESTINATION_PRIVATE_IP \
  --remote-project /opt/execsnap

sudo python3 tests/linux_coordination_smoke.py \
  --recovery-test \
  --remote-node root@DESTINATION_PRIVATE_IP \
  --remote-project /opt/execsnap
```

## Multi-node coordination

Phase 7 adds a durable coordinator, per-node credentials, heartbeats, checkpoint-aware scheduling, execution ownership, supervisor lease fencing and restart reconciliation. See [setup, commands and recovery](PHASE7.md).

## Consistent checkpoint sets

Phase 8 adds a durable freeze/capture/commit barrier across selected coordinated executions. Verified participant snapshots are retained with a complete immutable group manifest. See [commands, failure recovery and the supported consistency profile](PHASE8.md).

## Distributed rollback and branching

Phase 9 restores committed checkpoint sets as independent groups, with source fencing for rollback and a paused preparation barrier before release. See [commands, recovery behavior and limitations](PHASE9.md).

## Kubernetes integration

Phase 10 adds Kubernetes custom resources for execution, checkpoint and recovery, with a TLS coordinator deployment and safe deletion reconciliation. See [deployment, commands and supported scope](PHASE10.md).

## 🗺️ What’s next

The core documented Linux workflows have passed the tests listed above. Remaining work includes:

- **Phase 11 — coordinator high availability:** the current SQLite coordinator is not a replicated HA control plane. Restart and outage-fencing tests do not establish automatic coordinator failover.
- **Phase 12 — further production hardening:** existing authentication, fencing and integrity checks do not complete this roadmap phase.
- **Kubernetes verification:** Phase 10 integration exists, but was intentionally excluded from the latest manual test cycle.
- **Portability and durability follow-up:** generalize the Ubuntu-specific VM module packaging and extend crash testing beyond the explicitly flushed setup.

Project status should be described as **validated for the documented tested profiles, with remaining compatibility and production work**, rather than universally complete.

## ⚠️ Important boundary

CRIU compatibility depends on the workload and kernel. Some socket types, namespaces, open descriptors, and process configurations cannot be restored universally. Checkpoint images may contain application memory and secrets, so protect the store, API token, backups, and reverse-proxy boundary.

---

<div align="center"><strong>⚡ Checkpoint bold. Branch safely. Restore with confidence.</strong></div>
