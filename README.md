# ⚡ ExecSnap

> **Checkpoint a running Linux process. Branch it. Restore it. Keep going.**

ExecSnap is a CRIU-powered, single-host Linux platform for capturing live process state and bringing it back later. It combines memory checkpoints, application-data workspaces, incremental deltas, integrity verification, and production operations tooling in one system.

Built and validated on an Ubuntu EC2 host with **CRIU 4.2**.

## 🚀 What it does

- Saves a live process with its memory state intact.
- Restores that process later from the exact checkpoint.
- Creates independent branches from a shared baseline.
- Gives every branch its own writable application-data workspace.
- Stores snapshots by content hash and verifies them before restore.
- Creates compact incremental checkpoints for changed state.
- Runs as a hardened single-host service with backups, metrics, and a durable operation ledger.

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

sudo cp /opt/execsnap/deploy/execsnap.service /etc/systemd/system/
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
sudo python3 tests/linux_workspace_smoke.py --ready-runs 3
```

## 🗺️ What’s next

The current release targets one production Linux host. The next major phase is multi-server storage, remote restore, and distributed scheduling.

## ⚠️ Important boundary

CRIU compatibility depends on the workload and kernel. Some socket types, namespaces, open descriptors, and process configurations cannot be restored universally. Checkpoint images may contain application memory and secrets, so protect the store, API token, backups, and reverse-proxy boundary.

---

<div align="center"><strong>⚡ Checkpoint bold. Branch safely. Restore with confidence.</strong></div>
