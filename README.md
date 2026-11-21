<div align="center">
  <img src="assets/execsnap-hero.svg" alt="ExecSnap — Checkpoint. Branch. Restore." width="100%" />

  <br />

  <strong>CRIU-powered process checkpointing for a production-oriented single Linux host.</strong>

  <br /><br />

  <img src="https://img.shields.io/badge/platform-Linux-FCC624?style=for-the-badge&amp;logo=linux&amp;logoColor=black" alt="Linux" />
  <img src="https://img.shields.io/badge/runtime-CRIU_4.2-0EA5E9?style=for-the-badge" alt="CRIU 4.2" />
  <img src="https://img.shields.io/badge/release-v0.1.0-14B8A6?style=for-the-badge" alt="v0.1.0" />
  <img src="https://img.shields.io/badge/validation-EC2_passed-22C55E?style=for-the-badge" alt="EC2 validation passed" />
</div>

<br />

## What is ExecSnap?

ExecSnap captures a live Linux process, including its in-memory state, then lets you restore or branch that state later. It pairs CRIU images with content-addressed storage, independent writable workspaces, incremental checkpoints, a durable control-plane API, and verified backup/recovery tooling.

```text
RUNNING PROCESS  →  CHECKPOINT  →  BRANCH  →  RESTORE  →  CONTINUE EXECUTION
```

## Why it matters

| ⚡ Resume state | 🌿 Branch safely | 🛡️ Recover confidently |
| --- | --- | --- |
| Restore a process from a known memory snapshot. | Create multiple experiments from one baseline. | Verify every object, audit the store, and create offline backups. |

## Production validation

> **Validated on Ubuntu EC2 with CRIU 4.2.**

| Check | Result |
| --- | :---: |
| CRIU and kernel prerequisite check | ✅ Passed |
| Memory token persisted across restore | ✅ Passed |
| Counter rewound and process resumed | ✅ Passed |
| Filesystem checkout preserved | ✅ Passed |
| Independent writable branch workspaces | ✅ Passed |
| Packed incremental delta restore | ✅ Passed |
| Median restore → first fresh write | **227 ms** |
| Systemd service, health, readiness, metrics, backup timer | ✅ Passed |

## The stack

```mermaid
flowchart LR
    A["CLI / API Client"] --> B["ExecSnap Service"]
    B --> C["SQLite Ledger"]
    B --> D["CRIU Engine"]
    D --> E["Content-Addressed Store"]
    D --> F["Linux Process"]
    E --> G["Verified Offline Backup"]
```

## Core capabilities

```text
┌─────────────────────┬─────────────────────────────────────────────────────┐
│ Checkpoint engine   │ dump · restore · branch · diff · inspect · history  │
├─────────────────────┼─────────────────────────────────────────────────────┤
│ Data workspaces     │ capture · checkout · private write copies · commit  │
├─────────────────────┼─────────────────────────────────────────────────────┤
│ Incremental state   │ packed deltas · verify · repack · benchmark         │
├─────────────────────┼─────────────────────────────────────────────────────┤
│ Control plane       │ API · SQLite ledger · idempotency · metrics          │
├─────────────────────┼─────────────────────────────────────────────────────┤
│ Operations          │ systemd · TLS proxy template · backup · recovery     │
└─────────────────────┴─────────────────────────────────────────────────────┘
```

## 60-second workflow

```bash
# 1. Start a checkpointable workload.
python3 execsnap.py run --checkpointable demo -- \
  python3 examples/memory_worker.py /tmp/state.json

# 2. Capture and verify its state.
python3 execsnap.py checkpoint-run demo base
python3 execsnap.py verify base

# 3. Create a new branch and restore it.
python3 execsnap.py branch base experiment
python3 execsnap.py restore experiment
```

## Branch with private application data

```bash
# Capture data with a checkpoint.
python3 execsnap.py checkpoint <PID> base --files /srv/my-app/data

# Give a branch its own writable data tree.
python3 execsnap.py workspace base branch-a
python3 execsnap.py branch-run base branch-a --workspace branch-a
```

ExecSnap uses filesystem reflinks when available; otherwise it creates safe private copies. The source checkpoint stays unchanged.

## Incremental checkpoints

```bash
python3 execsnap.py checkpoint-branch branch-a release-2 --incremental
python3 execsnap.py verify-delta release-2
python3 execsnap.py restore-delta release-2

# Compare packed layout performance.
python3 execsnap.py repack-delta release-2 release-2-packed
python3 execsnap.py benchmark-delta release-2 --compare release-2-packed --runs 6
```

## Control plane

The service is loopback-only by design and has a durable SQLite operation ledger.

| Endpoint | What it does |
| --- | --- |
| `GET /healthz` | Local process health |
| `GET /readyz` | Authenticated CRIU + store readiness |
| `GET /metrics` | Authenticated Prometheus metrics |
| `POST /v1/operations` | Submit checkpoint, restore, branch, stop, verify, or audit work |
| `GET /v1/operations/<id>` | Poll the durable operation state |

Use an `Idempotency-Key` header on mutations: retrying a request will return the original operation rather than running it twice.

## Deploy it

```bash
# On a dedicated Linux CRIU host.
sudo mkdir -p /opt/execsnap
sudo cp -a ~/execsnap/. /opt/execsnap/

sudo install -d -m 0750 /var/lib/execsnap /var/log/execsnap
sudo install -d -m 0700 /etc/execsnap
sudo sh -c 'umask 077; openssl rand -hex 32 > /etc/execsnap/api.token'

sudo cp /opt/execsnap/deploy/execsnap.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now execsnap

# Full host acceptance test.
sudo bash /opt/execsnap/deploy/validate_host.sh --full
```

For the full production guide—TLS, Nginx, backup schedules, restore drills, monitoring, and incident response—read [deploy/OPERATIONS.md](deploy/OPERATIONS.md).

## Safety built in

```bash
# Dry-run first. Add --apply only after reviewing the plan.
python3 execsnap.py delete-snapshot obsolete-release
python3 execsnap.py gc
```

- `fsck` verifies content-addressed objects and references.
- Snapshot deletion is blocked when branch or delta dependencies exist.
- Garbage collection refuses to run on an unhealthy store.
- Offline backups include a file-hash manifest; restore validates it before publishing a recovered store.

## Develop and test

```bash
# Portable suite.
python3 -m unittest discover -s tests

# Real CRIU validation on a privileged Linux host.
sudo python3 tests/linux_smoke.py
sudo python3 tests/linux_workspace_smoke.py --ready-runs 3
```

The repository includes Linux CI, a manually triggered privileged CRIU workflow, and a version-tag release build workflow.

## Important boundaries

ExecSnap targets **one dedicated Linux host**. CRIU support is workload- and kernel-dependent: some sockets, namespaces, open descriptors, and process types cannot be restored universally. Snapshot images can contain application memory and credentials—protect the store, API token, backups, and reverse-proxy boundary.

Multi-server storage and remote restore are the next planned phase.

---

<div align="center">
  <strong>Checkpoint bold. Branch safely. Restore with confidence.</strong>
</div>
