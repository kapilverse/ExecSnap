# ⚡ ExecSnap

> **Checkpoint a running Linux process. Branch it. Restore it. Keep going.**

ExecSnap is a CRIU-powered Linux platform for capturing live process state and bringing it back later. It combines private execution branches, incremental storage, cross-host migration, coordinated checkpoint/recovery groups, and Kubernetes request integration.

Built and validated on an Ubuntu EC2 host with **CRIU 4.2**.

## 🚀 What it does

- Saves a live process with its memory state intact.
- Restores that process later from the exact checkpoint.
- Creates independent branches from a shared baseline.
- Gives every branch its own writable application-data workspace.
- Stores snapshots by content hash and verifies them before restore.
- Creates compact incremental checkpoints for changed state.
- Runs as a hardened single-host service with backups, metrics, and a durable operation ledger.
- Coordinates isolated executions and consistent checkpoint/recovery groups across enrolled Linux nodes.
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

## 🧪 Real host validation

ExecSnap has been tested end-to-end on EC2, not only through mocked unit tests.

- Process memory token survived restore.
- Execution counter rewound to checkpoint state and continued running.
- Captured files were restored correctly.
- Two branches ran independently with separate writable workspaces.
- Packed incremental checkpoints were created, verified, expanded, and restored.
- Median checkpoint restore to first fresh write: **227 ms** on the validated host.
- Systemd service, authenticated readiness checks, metrics, and daily offline backup all passed.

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

Use `fork` to record ancestry and `start` to launch one execution from that reference. A start creates a fresh copy of the captured data, mounts it at the original path in a private mount namespace, and asks CRIU to restore the task stopped. The supervisor verifies the task and its resources before resuming it.

See [Phase 3 commands, workload requirements and verification](PHASE3.md).

**Validation for this revision.** The Linux namespace integration ran on Ubuntu 24.04 under WSL2 with a fixture backend. It exercised private mounts, concurrent branches, independent stop, a rejected external descriptor, and child checkpoint lineage. Native CRIU execution of this workflow remains unverified. The earlier EC2 results above describe the pre-existing workflows.

## Phases 4 and 5

The CLI now supports direct incremental captures, version 3 delta payload deduplication, frozen process-tree manifests, and managed Docker checkpoint/restore. See [commands, supported scope, recovery and acceptance tests](PHASE4_5.md). Native incremental, process-tree, thread and Docker acceptance results are recorded in [VALIDATION.md](VALIDATION.md).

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
- `fsck` audits references, objects, filesystem snapshots, and delta archives.
- Snapshot deletion and garbage collection are dry-run by default.
- A snapshot cannot be deleted while branches or deltas still depend on it.
- Backups carry a file-hash manifest; restore verifies it before publishing recovered data.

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
python3 -m unittest discover -s tests

# Real CRIU tests on a privileged Linux host.
sudo python3 tests/linux_smoke.py
sudo python3 tests/linux_threads_smoke.py
sudo python3 tests/linux_open_file_smoke.py
sudo python3 tests/linux_process_tree_smoke.py
sudo python3 tests/linux_tcp_smoke.py
sudo python3 tests/linux_branch_smoke.py
sudo python3 tests/linux_workspace_smoke.py --ready-runs 3
```

To test power loss and disk exhaustion, run
`bash tests/linux_storage_vm.sh /path/to/kernel /path/to/seed-store` on x86-64 Linux.
The seed store must contain a verified checkpoint named `base` with captured files.
The harness uses QEMU, static BusyBox with cpio, mkfs.ext4, and a kernel with built-in
virtio block, virtio 9p, and ext4 support. It mounts the seed read-only, interrupts
a workspace commit on a new 128 MiB guest disk, and tests recovery from a full disk.
Two further power cuts interrupt delta repacking immediately before and after the
archive receives its final name. After reboot the test reconstructs each recovered
or retried archive and compares its memory image and filesystem hashes with the
committed revision. The printed temporary directory retains the disk and console logs.

The TCP test restores an idle loopback listener and connects a fresh client to its original port. It also checks that a rejected checkpoint of an established connection leaves the original session usable. The CRIU dump error during that check is expected.

## Cross-machine migration

Phase 6 now includes source fencing and recovery, compatibility admission, verified export/import, and repeat-safe destination startup. Native acceptance passed over SSH between two separate QEMU/KVM Linux guests. See [Phase 6 commands and limits](PHASE6.md) and [validation results](VALIDATION.md).

## Multi-node coordination

Phase 7 adds a durable coordinator, per-node credentials, heartbeats, checkpoint-aware scheduling, execution ownership, supervisor lease fencing and restart reconciliation. See [setup, commands and recovery](PHASE7.md).

## Consistent checkpoint sets

Phase 8 adds a durable freeze/capture/commit barrier across selected coordinated executions. Verified participant snapshots are retained with a complete immutable group manifest. See [commands, failure recovery and the supported consistency profile](PHASE8.md).

## Distributed rollback and branching

Phase 9 restores committed checkpoint sets as independent groups, with source fencing for rollback and a paused preparation barrier before release. See [commands, recovery behavior and limitations](PHASE9.md).

## Kubernetes integration

Phase 10 adds Kubernetes custom resources for execution, checkpoint and recovery, with a TLS coordinator deployment and safe deletion reconciliation. See [deployment, commands and supported scope](PHASE10.md).

## 🗺️ What’s next

The current release supports the documented Linux checkpoint, migration and coordinated execution profiles. High availability and further production hardening remain roadmap phases.

## ⚠️ Important boundary

CRIU compatibility depends on the workload and kernel. Some socket types, namespaces, open descriptors, and process configurations cannot be restored universally. Checkpoint images may contain application memory and secrets, so protect the store, API token, backups, and reverse-proxy boundary.

---

<div align="center"><strong>⚡ Checkpoint bold. Branch safely. Restore with confidence.</strong></div>
