# ExecSnap — Complete User and Operator Guide

> A practical, end-to-end guide to what ExecSnap is, exactly what it does, and how to run it.

---

## 1. What ExecSnap is

ExecSnap is a **CRIU-powered checkpoint/restore platform for Linux processes**. It captures a *running* program — its memory, its execution position, and the kernel state CRIU can describe — stores that capture safely and for the long term, and later resumes or duplicates it.

The key distinction from a backup:

| | File backup | ExecSnap checkpoint |
|---|---|---|
| What is saved | Files on disk | Live process memory + execution state (+ optional data directory) |
| What you get back | Files | A *running process* that continues from the exact saved point |
| Repeats | One copy per backup | Many independent branches from one immutable baseline |

The project is built around one core object — an **immutable, content-addressed checkpoint** — and layers on top of it:

1. A content-addressed store with integrity verification.
2. Private, writable application-data **workspaces** for branches.
3. **Incremental** (delta) checkpoints for changed state.
4. Cross-host **migration** bundles.
5. A multi-node **coordinator** with leases and fencing.
6. Consistent **checkpoint sets** and distributed **rollback/branching**.
7. A **Kubernetes** controller for the same operations.
8. A **replicated (etcd-backed)** coordinator for high availability.
9. An authenticated local **service API** with a durable operation ledger.
10. Verified offline **backup/restore**, `fsck`, and safe lifecycle management.

### What it is *not*

- Not a general backup tool.
- Not a container runtime (though it can checkpoint managed Docker containers).
- Not a universal CRIU wrapper: CRIU compatibility depends on the kernel and workload. Some sockets, namespaces, open descriptors, and process shapes cannot be restored.
- Not a transaction manager: **external side effects** (payments, emails, remote API calls, databases) are **not** rolled back. Your application must be idempotent.
- Not Windows-native: the store/inspection logic runs on Windows, but native checkpoint and restore require Linux.

A checkpoint image can contain secrets and full application memory. Treat the store, operation diagnostics, API token, backups, and transport channels as sensitive production data.

---

## 2. What it actually does — capability map

| Capability | Commands / components | Phase |
|---|---|---|
| Capture a live process | `checkpoint` | 1 |
| Store, verify, inspect, audit | `verify`, `inspect`, `history`, `fsck` | 1–2 |
| Restore a baseline | `restore` | 1 |
| Independent branches with private data | `fork`, `start`, `branch`, `branch-run`, `workspace` | 3 |
| Managed runs | `run`, `checkpoint-run`, `checkpoint-branch`, `status`, `stop` | 3 |
| Incremental / delta storage | `--parent`, `checkpoint-branch --incremental`, `verify-delta`, `restore-delta`, `repack-delta`, `benchmark-delta` | 4 |
| Process trees, threads, containers | `checkpoint-tree`, `container-*` | 5 |
| Cross-host migration | `migration-capture/export/import/check/restore/resume` | 6 |
| Multi-node coordinator | `coordinator_api.py`, `node_agent.py`, `cluster-*` | 7 |
| Consistent checkpoint sets | `cluster-checkpoint*` | 8 |
| Distributed rollback/branching | `cluster-branch`, `cluster-rollback`, `cluster-recovery*` | 9 |
| Kubernetes integration | `kubernetes-render`, `kubernetes_controller.py` | 10 |
| Replicated coordinator (etcd HA) | `replicated_coordinator.py`, `replicated_admin.py` | 11–12 |
| Local control-plane service | `execsnap_service.py` | 1 |
| Backup / restore / GC / lifecycle | `backup_store.py`, `restore_backup.py`, `delete-snapshot`, `gc` | 2 |

The project is organized in numbered **phases**; each has its own document in the repo root (`PHASE3.md` … `PHASE11_12.md`). Reading those is the fastest way to go deeper on any one area.

---

## 3. Prerequisites and platform matrix

### Python

- **Python 3.10+** is required (`pyproject.toml`: `requires-python = ">=3.10"`).
- **The core and service use only the standard library.** No `pip install` is needed to run ExecSnap or its tests.
- `build_project_report.py` is the only script with a third-party dependency (`reportlab`), and it is optional.

### Operating systems

| Feature | Linux | Windows |
|---|---|---|
| Store, verify, inspect, history, `fsck`, `diff`, `workspace` materialization | ✅ | ✅ (paths/`fsync` degrade safely) |
| Portable unit test suite | ✅ | ✅ (with expected skips) |
| Native `checkpoint` / `restore` / `criu` | ✅ | ❌ |
| `doctor`, managed `run`, independent `start`, workspaces bound into namespaces | ✅ | ❌ |
| Migration, coordination, Kubernetes, HA | ✅ | ❌ |

### Linux host requirements for native operations

Run as **root** (or with the privileges CRIU needs). You need:

- `criu` on `PATH` (`sudo criu --version`). Validated with **CRIU 4.2 / 4.2.1** on Ubuntu 24.04.
- `util-linux` tools: `unshare`, `nsenter`, `mount`.
- A kernel with **pidfd** support (`os.pidfd_open`) — used by `stop`/`start`.
- Kernel/mount namespace, `/proc`, and cgroup access for limits.
- Docker Engine with **experimental checkpoint support** only if you use `container-*` (Docker Desktop, remote, and rootless are out of scope).
- For HA: **etcd 3.4/3.6** (`etcd` + `etcdctl`).
- For VM/power-loss tests: QEMU/KVM, `qemu-img`, `ip`, `openssl`, static BusyBox, `mkfs.ext4`, `modinfo`, `zstd`.

### Windows checkout

The portable suite is the only supported workflow:

```powershell
python -m unittest discover -s tests -q
Write-Host "Test exit code: $LASTEXITCODE"
```

Passing here proves the store/inspection logic; it does **not** validate CRIU.

---

## 4. Install

### Option A — run from a checkout (development / evaluation)

```bash
git clone <repo-url> ~/execsnap
cd ~/execsnap
python3 execsnap.py doctor       # Linux only; verifies CRIU prerequisites
```

Nothing else is needed. The store defaults to `.execsnap/` inside the current directory. Override it anywhere with:

```bash
export EXECSNAP_STORE=/path/to/store
```

### Option B — dedicated production host

```bash
# 1. System prerequisites (Ubuntu example)
sudo apt-get install -y python3 criu util-linux openssl

# 2. Project files (must NOT be inside the store)
sudo mkdir -p /opt/execsnap
sudo cp -a ~/execsnap/. /opt/execsnap/

# 3. Directories
sudo install -d -m 0750 /var/lib/execsnap /var/log/execsnap
sudo install -d -m 0700 /etc/execsnap

# 4. API token
sudo sh -c 'umask 077; openssl rand -hex 32 > /etc/execsnap/api.token'

# 5. Systemd units (API + privileged worker)
sudo cp /opt/execsnap/deploy/execsnap.service \
        /opt/execsnap/deploy/execsnap-worker.service \
        /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now execsnap

# 6. Acceptance gate
sudo bash /opt/execsnap/deploy/validate_host.sh
sudo bash /opt/execsnap/deploy/validate_host.sh --full   # real restore/workspace suites
```

Optional: `pip install .` exposes console scripts (`execsnap`, `execsnap-service`, `execsnap-coordinator`, `execsnap-node`, `execsnap-backup`, `execsnap-restore`, `execsnap-kubernetes`). Running `python3 execsnap.py` works without installing.

---

## 5. The store: what lands on disk

```
<store>/                     default .execsnap/, override with EXECSNAP_STORE
├── refs/                    Named snapshot references (small JSON files)
├── objects/                 Immutable CRIU image trees, named by SHA-256
├── files/                   Immutable application-data trees, named by v2- SHA-256
├── deltas/                  Incremental checkpoint archives (.zip)
├── blocks/                  Shared deduplicated delta blocks (v4 archives)
├── workspaces/              Materialized writable branch data
├── runs/                    Managed-workload and execution metadata (JSON)
├── operations/              CRIU diagnostics, restored PIDs, timing traces
├── logs/                    Managed workload stdout/stderr
├── checkpoint_pins/         Retention pins for coordinated checkpoint sets
├── migrations/              Source fences for migration
├── staging/                 In-flight work; never a published snapshot
└── control.db               SQLite operation ledger (service mode)
```

A **reference** is tiny and points at an immutable object:

```json
{
  "object": "sha256-of-criu-image-tree",
  "files_object": "v2-sha256-of-application-tree",
  "files_source": "/srv/my-app/data",
  "created_at": 1732200000.0,
  "branched_from": "base"
}
```

Many references can point at one object, so `branch` is cheap and never mutates the baseline. References are published atomically; a duplicate name is rejected rather than silently overwritten.

**Integrity model:**

- Memory objects are hashed from relative path + size + contents.
- Filesystem objects use a versioned identity (`v2-…`) that also covers directories and permission bits.
- Symlinks and special files are rejected everywhere.
- `restore` never hands the immutable object to CRIU directly: it makes a private verified copy first.

---

## 6. Quick start: the end-to-end workflow

Run on a **root Linux shell** with CRIU installed.

```bash
set -eu
cd /opt/execsnap
python3 execsnap.py doctor

# 1. Start a checkpointable workload.
python3 execsnap.py run --checkpointable demo -- \
  python3 examples/memory_worker.py /tmp/state.json

# 2. Capture it while it keeps running.
python3 execsnap.py checkpoint-run demo base
python3 execsnap.py verify base

# 3. Branch, then restore the branch.
python3 execsnap.py branch base experiment
python3 execsnap.py restore experiment

# 4. Inspect what happened.
python3 execsnap.py list
python3 execsnap.py status
python3 execsnap.py inspect base
python3 execsnap.py history experiment
```

What you should observe (this is exactly what `tests/linux_smoke.py` asserts):

1. The worker keeps writing a JSON file with a random in-memory `token` and a `counter`.
2. At the checkpoint, memory holds a specific token and counter.
3. The original keeps advancing.
4. After `restore`, the **token is unchanged** (memory preserved) but the **counter rewinds** to the checkpoint (execution state preserved), and then starts advancing again.
5. If you checkpointed with `--files`, a `checkout` of the branch reproduces the captured data directory exactly.

> A restored `memory_worker.py` exits on its own after roughly 20 seconds. That is expected.

### Stop and clean up

```bash
python3 execsnap.py stop demo            # stops the managed run (pidfd-verified)
python3 execsnap.py delete-snapshot base # dry run; shows dependents
python3 execsnap.py gc --apply           # only removes unreferenced valid objects
```

---

## 7. Command reference, grouped by task

All commands run through `python3 execsnap.py <command> …` (or the installed `execsnap` entry point). Every command takes `EXECSNAP_STORE`.

### 7.1 Environment and diagnostics

| Command | Purpose |
|---|---|
| `doctor` | Checks Linux, `criu` presence, and `criu check`. Run first. |
| `list` | Print every reference and its object hash. |
| `status` | JSON status of all managed runs and executing branches. |
| `storage-stats` | Referenced logical bytes vs unique object bytes vs delta bytes. |

### 7.2 Capture and restore

| Command | Purpose |
|---|---|
| `checkpoint PID NAME [--files DIR \| --branch-files DIR] [--parent NAME] [--pre-dump-rounds 0-8]` | Dump a live PID. `--branch-files` copies data from a frozen post-dump hook (consistent); `--files` copies after the process resumes (legacy). `--parent` stores a verified delta — requires `--branch-files`. |
| `checkpoint-tree PID NAME [--branch-files DIR] [--parent NAME]` | Capture a process tree (descendants + threads) plus a manifest. |
| `checkpoint-run RUN NAME [--files DIR]` | Checkpoint a workload started with `run --checkpointable`. |
| `verify NAME` | Recompute object and filesystem hashes. |
| `inspect NAME` | Full metadata, image inventory, and captured file inventory. |
| `history NAME` | Ancestry chain, newest first. |
| `restore NAME [--sandbox]` | Restore detached. `--sandbox` uses `criu-ns` (new PID/mount namespace) so the tree can be dumped again. |
| `checkout NAME DEST` | Materialize the captured data directory to a new path (no process). |
| `diff LEFT RIGHT` | Compare image and filesystem inventories of two snapshots. |

### 7.3 Managed workloads

| Command | Purpose |
|---|---|
| `run NAME [--checkpointable \| --isolated] [--memory-max V] [--pids-max N] [--cpu-max V] -- CMD…` | Launch a workload. `--checkpointable` = host namespace, checkpointable. `--isolated` = nested PID/mount/net namespaces (not checkpointable via `checkpoint-run`). `--memory-max` etc. create a cgroup under `/sys/fs/cgroup/execsnap/NAME`. |
| `stop NAME` | Sends `SIGTERM` via pidfd after verifying the recorded process identity. |

### 7.4 Independent execution branches (Phase 3)

| Command | Purpose |
|---|---|
| `fork SOURCE NAME` | Create an execution branch reference. Requires captured files. |
| `start NAME` | Reserve the name, copy images+data privately, bind-mount data at the original path in new namespaces, restore stopped, verify, then resume. Retry a failed execution with a **fresh** name. |
| `branch SOURCE NAME` | Lightweight reference-only branch (no private execution). |
| `branch-run SOURCE NAME [--workspace WS]` | Restore a branch, optionally with a prepared workspace bind-mounted. |
| `workspace SOURCE NAME` | Materialize a private writable copy of captured data (reflink if supported). |
| `workspace-diff NAME` | JSON diff of workspace vs its base. |
| `workspace-commit NAME REVISION` | Capture workspace changes as a new snapshot revision. |
| `attach-workspace RUN WORKSPACE` | Bind a workspace into a live `branch-run` runtime (requires `branch-run`). |

### 7.5 Incremental checkpoints (Phase 4)

| Command | Purpose |
|---|---|
| `checkpoint PID NAME --branch-files DIR --parent PARENT` | Direct incremental capture. |
| `checkpoint-branch RUN NAME [--incremental]` | Checkpoint a live branch, optionally as a delta against its parent. |
| `verify-delta NAME` | Reconstruct and verify an archive. |
| `restore-delta NAME [--trace]` | Restore with a private copy of captured files. |
| `expand-checkpoint DELTA NAME` | Turn a delta into a full snapshot reference (do this before using it as the next parent). |
| `repack-delta DELTA NAME [--shared-blocks]` | Write a verified packed copy; `--shared-blocks` makes a store-shared v4 archive. |
| `benchmark-delta DELTA [--compare OTHER] [--runs N]` | Time verified reconstruction. |

### 7.6 Containers (Phase 5)

```bash
python3 execsnap.py container-run demo python:3.12-slim -- python3 -c 'import time; time.sleep(3600)'
python3 execsnap.py container-status demo
python3 execsnap.py container-checkpoint demo container-base
python3 execsnap.py container-restore container-base demo-restored
python3 execsnap.py container-stop demo-restored
```

Managed containers get private PID/IPC namespaces, no networking, a fixed hostname, and `seccomp unconfined`. Volumes, bind mounts, tmpfs, devices, TTYs, restarts, privileged mode, and shared host namespaces are rejected. **Docker 29 container restore is a known unsupported combination**; validated with Docker 27.5.1.

### 7.7 Migration (Phase 6)

```bash
# Source
python3 execsnap.py migration-capture "$PID" migration-base --files /srv/app/data --stop-source
python3 execsnap.py migration-export migration-base /srv/transfer/migration.zip
# Destination
python3 execsnap.py migration-import /srv/transfer/migration.zip
python3 execsnap.py migration-check migration-base
python3 execsnap.py migration-restore migration-base migrated-run
python3 execsnap.py status
python3 execsnap.py stop migrated-run
# Recover the source only after the destination stopped
python3 execsnap.py migration-source-status migration-base
python3 execsnap.py migration-resume migration-base --destination-stopped
```

Compatibility admission requires matching architecture, kernel release, CPU model/features, page size, CRIU version, and executable/library hashes. Bundles contain process memory — move them over authenticated encrypted channels only.

### 7.8 Multi-node coordination (Phase 7)

```bash
# Coordinator host
sudo install -d -m 0700 /var/lib/execsnap-cluster
sudo python3 execsnap.py cluster-token-create /var/lib/execsnap-cluster/admin.token
sudo python3 coordinator_api.py \
  --database /var/lib/execsnap-cluster/control.db \
  --token-file /var/lib/execsnap-cluster/admin.token \
  --lease-seconds 20 --port 8790

# Enroll nodes
sudo python3 execsnap.py cluster-node-add node-a --url http://127.0.0.1:8790 \
  --token-file /var/lib/execsnap-cluster/admin.token \
  --node-token-file /var/lib/execsnap-cluster/node-a.token \
  --capacity 2 --labels '{"zone":"test"}'

# Node host (token at /etc/execsnap/node.token, mode 0600)
sudo python3 node_agent.py --node node-a --coordinator http://127.0.0.1:8790 \
  --token-file /etc/execsnap/node.token --store /var/lib/execsnap-node --interval 2

# Admin: submit and inspect
sudo -E python3 execsnap.py cluster-submit base experiment-a \
  --url http://127.0.0.1:8790 --token-file /var/lib/execsnap-cluster/admin.token \
  --key experiment-a --labels '{"zone":"test"}'
python3 execsnap.py cluster-nodes   --url … --token-file …
python3 execsnap.py cluster-jobs    --url … --token-file …
python3 execsnap.py cluster-history JOB_ID --url … --token-file …
python3 execsnap.py cluster-cancel  JOB_ID --url … --token-file …
python3 execsnap.py cluster-drain   node-a --url … --token-file …
python3 execsnap.py cluster-enable  node-a --url … --token-file …
python3 execsnap.py cluster-fence   JOB_ID --confirmed-stopped --url … --token-file …
```

Ownership semantics you must internalize:

- A missed heartbeat marks ownership **unknown**; the slot stays reserved; nothing is auto-released.
- An unreachable agent is **not** proof that its process stopped.
- `cluster-fence --confirmed-stopped` is only for after you have *independently* verified termination.
- Run names are reserved for the lifetime of their execution history; use a fresh name for a new attempt.

### 7.9 Consistent checkpoint sets (Phase 8)

```bash
python3 execsnap.py cluster-jobs --url … --token-file …          # pick running job IDs
python3 execsnap.py cluster-checkpoint save-001 "$JOB_A" "$JOB_B" \
  --key save-001 --timeout 120 --url … --token-file …
python3 execsnap.py cluster-checkpoint-status "$CHECKPOINT_ID"   --url … --token-file …
python3 execsnap.py cluster-checkpoints                          --url … --token-file …
python3 execsnap.py cluster-checkpoint-manifest "$CHECKPOINT_ID" --output /srv/m.json --url … --token-file …
python3 execsnap.py cluster-checkpoint-abort    "$CHECKPOINT_ID" --url … --token-file …
```

1–32 distinct running jobs, timeout 5–3600 s. The barrier is: journal intent → SIGSTOP via pidfd → verify → CRIU dump `--leave-stopped` + frozen file copy → bind barrier proof + retention pin → commit manifest in one transaction → release. The consistent cut exists between the last freeze and the first resume.

### 7.10 Distributed rollback and branching (Phase 9)

```bash
python3 execsnap.py cluster-branch   "$CHECKPOINT_ID" experiment-001 --key … --timeout 120 --url … --token-file …
python3 execsnap.py cluster-rollback "$CHECKPOINT_ID" rollback-001   --key … --timeout 120 --url … --token-file …
python3 execsnap.py cluster-recoveries                              --url … --token-file …
python3 execsnap.py cluster-recovery-status "$RECOVERY_ID"          --url … --token-file …
python3 execsnap.py cluster-recovery-cancel "$RECOVERY_ID"          --url … --token-file …
```

Requires a **committed and fully released** Phase 8 set with the `isolated-frozen-barrier` profile and `paused-group-restore-v1` agent capability. Each member restores on its recorded node, paused, with a private data copy; a durable global decision releases them. Recovery states: `fencing → staging → preparing → releasing → running`, then `stopping / aborted / failed / completed`.

### 7.11 Kubernetes (Phase 10)

```bash
docker build -f deploy/kubernetes/Dockerfile -t registry.example.com/execsnap:phase10 .
docker push registry.example.com/execsnap:phase10

python3 execsnap.py kubernetes-render \
  --namespace execsnap --image registry.example.com/execsnap:phase10 \
  --storage 10Gi --output /tmp/execsnap-kubernetes.json
# optional: --storage-class YOUR_CLASS

kubectl create namespace execsnap
python3 execsnap.py cluster-token-create /secure/execsnap/admin.token
kubectl -n execsnap create secret generic execsnap-admin --from-file=admin.token=/secure/execsnap/admin.token
kubectl -n execsnap create secret generic execsnap-tls \
  --from-file=tls.crt=… --from-file=tls.key=… --from-file=ca.crt=…
kubectl apply -f /tmp/execsnap-kubernetes.json
kubectl wait --for=condition=Established crd/execsnapexecutions.execsnap.io --timeout=90s

# The controller is a separate long-running component (not an `execsnap` subcommand).
python3 kubernetes_controller.py \
  --coordinator https://execsnap-coordinator.execsnap.svc:8790 \
  --token-file /var/run/execsnap/admin.token --ca-file /var/run/execsnap/ca.crt
```

`kubernetes-render` writes to `--output` if given, otherwise prints the JSON to stdout. It refuses to overwrite an existing output file and rejects `latest` image tags.

Three CRDs: `ExecSnapExecution` (run a snapshot), `ExecSnapCheckpoint` (create a set from 1–32 executions), `ExecSnapRecovery` (branch or rollback a set). Specs are immutable; make a new resource for a new attempt. See `deploy/kubernetes/examples.json`. This does **not** checkpoint arbitrary Pods, restore container volumes, or move Services.

### 7.12 Replicated coordinator / HA (Phases 11–12)

```bash
# Bootstrap a NEW etcd-backed cluster exactly once (exits without serving)
python3 coordinator_api.py --etcd-endpoint https://127.0.0.1:2379 \
  --etcd-ca /etc/execsnap/etcd-ca.pem --etcd-cert /etc/execsnap/etcd-client.pem \
  --etcd-private-key /etc/execsnap/etcd-client.key \
  --token-file /etc/execsnap/admin.token --bootstrap-etcd

# Run each API replica
python3 coordinator_api.py --etcd-endpoint https://127.0.0.1:2379 \
  --etcd-ca … --etcd-cert … --etcd-private-key … \
  --token-file /etc/execsnap/admin.token --host 0.0.0.0 --port 8790 \
  --tls-cert /etc/execsnap/server.pem --tls-key /etc/execsnap/server.key \
  --max-connections 8

# Quiescent SQLite ↔ replicated migration
python3 replicated_admin.py import /secure/control.db --endpoint … --ca … --cert … \
  --private-key … --confirm-coordinators-stopped
python3 replicated_admin.py export /secure/control-backup.db --endpoint … --ca … --cert … --private-key …
```

State is stored as immutable 256 KiB SHA-256 chunks + an atomic manifest, capped at 32 MiB. A request reads linearly, evaluates on a private SQLite copy, then publishes only if the etcd revision matches — otherwise **HTTP 503**. Quorum loss fails closed; there is no local-authority fallback. Multiple replicas are safe because etcd runs Raft; there is no separate API leader lease. A sample HAProxy health-checked ingress is in `deployment/haproxy.cfg`, and a systemd unit in `deployment/execsnap-coordinator.service`.

---

## 8. The service API (single-host control plane)

```bash
python3 execsnap_service.py --role combined     # default; API + worker
python3 execsnap_service.py --role api          # HTTP only
python3 execsnap_service.py --role worker       # privileged CRIU worker only
```

Configuration (environment):

| Variable | Default |
|---|---|
| `EXECSNAP_STORE` | `/var/lib/execsnap` |
| `EXECSNAP_TOKEN_FILE` | `<store>/api.token` |
| `EXECSNAP_DATABASE` | `<store>/control.db` |
| `EXECSNAP_LISTEN` | `127.0.0.1` |
| `EXECSNAP_PORT` | `8787` |
| `EXECSNAP_LOG_FILE` | (stderr/log file) |

Endpoints:

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/healthz` | none | Liveness |
| GET | `/readyz` | Bearer | CRIU + store readiness |
| GET | `/metrics` | Bearer | Prometheus text metrics |
| POST | `/v1/operations` | Bearer | Create a durable async operation |
| GET | `/v1/operations/<id>` | Bearer | Read operation result |

Operation kinds: `checkpoint`, `restore`, `branch`, `verify`, `stop`, `fsck`, `prune_operations`.

Example:

```bash
TOKEN=$(cat /etc/execsnap/api.token)
curl -s -X POST http://127.0.0.1:8787/v1/operations \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: demo-checkpoint-1" \
  -H 'Content-Type: application/json' \
  -d '{"kind":"checkpoint","pid":1234,"name":"api-base","files":"/srv/app/data"}'
# -> {"id":"...","state":"queued","deduplicated":false}

curl -s http://127.0.0.1:8787/v1/operations/<id> -H "Authorization: Bearer $TOKEN"
```

Guarantees:

- One worker owns mutations for one store; CRIU and the snapshot store never race.
- `Idempotency-Key` makes retries safe.
- If the service restarts mid-operation, the operation is marked **failed**, never blindly replayed (external side effects make replay unsafe).
- The API binds to loopback only; put TLS/rate limiting/mTLS in front (see `deploy/nginx-execsnap.conf.example`).
- `prune_operations` is dry-run by default; pass `"apply": true` to actually prune.

---

## 9. Backups, integrity, and lifecycle

### Backup and restore

```bash
# Offline verified backup (takes the store lock, runs fsck, writes a hash manifest)
sudo EXECSNAP_STORE=/var/lib/execsnap \
  python3 backup_store.py /srv/execsnap-backups/execsnap-$(date +%F).tar.gz

# Restore to a NEW directory and verify
sudo python3 restore_backup.py /srv/execsnap-backups/execsnap-2026-11-21.tar.gz \
  /var/lib/execsnap-restored
sudo EXECSNAP_STORE=/var/lib/execsnap-restored python3 execsnap.py fsck
```

`restore_backup.py` rejects unsafe archive paths and links, validates the manifest, and publishes only after validation passes. Never overwrite a live store.

### Daily timer (systemd)

```bash
sudo cp /opt/execsnap/deploy/execsnap-backup.service /opt/execsnap/deploy/execsnap-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now execsnap-backup.timer
sudo systemctl start execsnap-backup.service   # run one now
journalctl -u execsnap-backup.service -n 40 --no-pager
```

The timer stops the service only for the duration of the backup and restarts it via an `EXIT` trap, even on failure. Put `/srv/execsnap-backups` on a separate encrypted volume.

### Coordinated state backup

```bash
python3 coordinator_backup.py /var/lib/execsnap-cluster/control.db /secure/backups/control-001.db
```

Uses SQLite's online backup API, verifies integrity and cluster identity, and refuses to overwrite. It does **not** contain process memory or files — back up node stores separately.

### Audit and cleanup

```bash
python3 execsnap.py fsck                 # references, objects, files, deltas, pins, cycles
python3 execsnap.py delete-snapshot old  # dry run; lists every dependent
python3 execsnap.py delete-snapshot old --apply
python3 execsnap.py gc                   # dry run
python3 execsnap.py gc --apply
```

- `delete-snapshot` is blocked while any workspace, branch, delta, execution-branch run, checkpoint set, or retention pin depends on the snapshot.
- `gc` refuses to run if `fsck` reports errors, and only removes *valid*, unreachable objects.
- Deletion and GC are **dry-run by default**.

---

## 10. Running the tests

### Portable suite (every platform)

```bash
python3 -m unittest discover -s tests -q
```

Reference result on Linux: **207 tests, `OK (skipped=2)`**. On Windows, platform tests skip. The logged `coordinator_readiness_failed` / `sqlite3.DatabaseError: unavailable` traceback is an intentional mocked failure — trust the final summary and exit code.

### Focused regression suites

```bash
python3 -m unittest tests.test_branch_release_failure tests.test_distributed_recovery -v
python3 -m unittest tests.test_replicated_coordinator tests.test_replicated_admin -v
```

### Native CRIU tests (root, Linux, CRIU)

```bash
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
sudo python3 tests/linux_migration_smoke.py [--destination root@HOST --remote-project /opt/execsnap]
sudo python3 tests/linux_coordination_smoke.py [--remote-node … --remote-project …]
sudo python3 tests/linux_coordination_smoke.py --checkpoint-test | --recovery-test
sudo python3 tests/linux_container_smoke.py --image python:3.12-slim
sudo python3 tests/linux_kubernetes_smoke.py --context kind-execsnap-phase10 [--native]
sudo python3 tests/linux_production_workload_smoke.py
```

### Service, storage, and HA

```bash
python3 tests/storage_stress.py --workers 8 --rounds 100
python3 tests/linux_ha_smoke.py --native-recovery --stress-rounds 100
sudo python3 tests/linux_ha_vm.py --image /path/to/ubuntu.qcow2 --ssh-key /path/to/key
sudo bash tests/linux_storage_vm.sh /path/to/kernel /path/to/seed-store
```

`linux_storage_vm.sh` tests power loss and disk exhaustion (ENOSPC) inside QEMU. Its seed store must contain a verified checkpoint named `base` with captured files, and the kernel must match the host's `.ko.zst` modules.

### CI

- `.github/workflows/ci.yml` runs the portable suite on Python 3.10–3.12 for Ubuntu.
- `.github/workflows/criu-integration.yml` is a **manual** workflow for the self-hosted `execsnap-criu` runner (disposable privileged VM). Never point it at a shared runner.

---

## 11. Troubleshooting

| Symptom | Meaning / fix |
|---|---|
| `checkpoint requires Linux` | Native dump/restore only runs on Linux. |
| `CRIU is required: install criu on Linux` | Install `criu`, put it on `PATH`, run as root. |
| `doctor` fails on `criu check` | Kernel/CRIU mismatch; check kernel version and CRIU build. |
| `CRIU produced no nonempty inventory.img` | The dump was rejected; inspect the printed operation diagnostics directory. |
| `incremental checkpoint data path differs from parent` | `--parent` requires the *same* canonical `--branch-files` path as the parent. |
| `--parent requires --branch-files` | Use the frozen-hook file capture, not `--files`. |
| `start requires an execution branch created with fork` | Create it with `fork`, not `branch`. |
| `run name already used` | Each name gets one execution attempt; use a fresh name. |
| `cannot safely stop this run` | Older records lack a verified identity; stop the workload manually. |
| `restore copy integrity verification failed` | Store corruption — run `fsck`, do not delete. |
| `snapshot has dependents; see the deletion plan` | Remove branches/workspaces/deltas first, or keep it. |
| `refusing garbage collection while fsck reports errors` | Fix integrity first; GC never runs on a sick store. |
| Service returns 401 | Missing/wrong bearer token, or token file permissions not `0600`. |
| Replicated coordinator returns 503 | Revision conflict or quorum loss. Retry idempotently; **do not** fall back to a local copy. |
| Docker restore fails on `/proc/0/ns/net` | Known Docker 29 incompatibility; use the validated 27.5.1 profile. |

For an incident: stop new requests, **preserve** `/var/lib/execsnap/operations` and the logs, run `fsck` without deleting, and restore into a **new** directory from the most recent verified backup.

---

## 12. Safety rules to live by

1. **Run on a dedicated Linux host/VM.** CRIU needs powerful privileges; do not install on a shared machine.
2. **Quiesce external writers before capture.** Prefer `--branch-files` (frozen post-dump hook) over `--files`.
3. **Never treat an unreachable agent as a stopped process.** Use fencing only after independent verification.
4. **Never auto-replay a failed operation.** It may have external side effects.
5. **Never overwrite a live store or database.** Restore to new paths; reconcile before accepting work.
6. **Never delete chunks from a running replicated cluster.** Use the documented export/import reclaim procedure.
7. **Protect memory images as secrets.** Store, diagnostics, token, backups, and transfer bundles can all contain application memory.
8. **Keep external side effects idempotent.** ExecSnap does not roll them back.

---

## 13. Validation status and known boundaries

The README records these tested profiles (as of the dated run):

- Native **Ubuntu 24.04**, kernel `6.17.0-20-generic`, Python 3.12.3, **CRIU 4.2.1**.
- Two **AWS EC2** Ubuntu hosts, kernel `7.0.0-1018-aws`, CRIU 4.2, matching `t3.micro`.
- **Windows** development checkout: portable suite only.
- Portable Linux suite: 207 tests, `OK (skipped=2)`.
- Replicated coordinator focused suite: 14 tests, `OK`.

Recorded native results include memory-token preservation, thread/tree restore, TCP listener restore, incremental pre-copy and shared blocks, cross-host EC2 migration, coordinated group checkpoints/recovery with fault injection, and three-VM etcd leader-loss/partition/rejoin.

Explicitly **not** established:

- Automatic coordinator failover in SQLite mode.
- Days-long soak, real 3–5-host production loads, or a physical failure domain (local VMs share one host).
- Arbitrary Kubernetes Pod checkpointing.
- Docker 29 container restore.
- Universal CRIU compatibility (kernel/workload dependent).

> **Documentation note:** the README and `build_project_report.py` reference `PRODUCTION_WORKLOAD_ACCEPTANCE.md`, but that file is not present in this checkout. The equivalent operator workflow is covered by `tests/linux_production_workload_smoke.py` (two CPU + two batch workloads) and the Phase documents. If you need the full acceptance runbook, it must be restored or re-created.

---

## 14. Source map

| File | Role |
|---|---|
| `execsnap.py` | Core CLI, content-addressed store, CRIU invocation, verify, workspaces, lifecycle. |
| `incremental.py` | Packed delta generation/reconstruction, shared blocks. |
| `private_copy.py` | Reflink-aware private copy abstraction. |
| `branch_runtime.py` | Independent-branch supervisor, identity checks, leases. |
| `process_tree.py` | Process-tree manifest capture. |
| `precopy.py` | CRIU dirty-page pre-copy rounds. |
| `execsnap_service.py` | Authenticated API, SQLite ledger, worker, metrics. |
| `store_lock.py` | Single-owner store lock. |
| `backup_store.py` / `restore_backup.py` | Verified offline backup / manifest-checked restore. |
| `migration_cli.py`, `migration_bundle.py`, `migration_compat.py` | Cross-host migration. |
| `container_runtime.py` | Managed Docker checkpoints. |
| `coordination.py`, `coordinator_api.py`, `node_agent.py`, `cluster_cli.py`, `distributed_*.py` | Multi-node coordination, checkpoint sets, recovery. |
| `replicated_coordinator.py`, `replicated_admin.py`, `coordinator_backup.py` | etcd-backed HA coordinator. |
| `kubernetes_controller.py`, `kubernetes_manifests.py` | CRD rendering and reconciliation. |
| `deploy/` | systemd units, nginx template, backup timer, host validation, Kubernetes Dockerfile/examples. |
| `deployment/` | HA coordinator systemd unit and HAProxy config. |
| `tests/` | Portable unit tests + privileged Linux integration/HA/VM harnesses. |
| `examples/` | `memory_worker.py`, `cpu_simulation.py`, `batch_worker.py`, `http_worker.py`, `branch_worker.py`. |

---

## 15. Suggested learning path

1. `python3 execsnap.py doctor` on a Linux host.
2. Run the Section 6 quick start; watch token preserved / counter rewound.
3. Run `tests/linux_smoke.py` and `tests/linux_workspace_smoke.py`.
4. Read `PHASE3.md` and try `fork` → `start` with two independent branches.
5. Read `PHASE4_5.md` and try incremental deltas + `storage-stats`.
6. Read `PHASE6.md` and do a two-host migration.
7. Read `PHASE7.md` → `PHASE8.md` → `PHASE9.md` for coordination, consistent sets, rollback.
8. Read `PHASE10.md` for Kubernetes; `PHASE11_12.md` + `OPERATIONS.md` for HA and operations.
9. Always run `deploy/validate_host.sh --full` after a kernel or CRIU upgrade.
