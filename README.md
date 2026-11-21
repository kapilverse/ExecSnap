# ExecSnap

**Production-oriented, single-host Linux checkpoint and restore platform built on CRIU.**

ExecSnap captures a running Linux process, its CRIU image, and optionally its application data. It restores that state, branches it into isolated writable workspaces, creates verified incremental checkpoints, and exposes the workflow through a durable local control-plane API.

> Status: **v0.1.0 single-host release**. The complete acceptance suite passed on an Ubuntu EC2 host with CRIU 4.2: memory restore, private workspaces, incremental delta restore, service readiness, and verified offline backup.

## Highlights

| Area | What ExecSnap provides |
| --- | --- |
| Checkpoints | CRIU dump, restore, verify, branch, diff, history, and audit |
| Application data | Captured filesystem trees, private workspaces, checkout, diff, and commit |
| Incremental state | Packed deltas, verified reconstruction, repacking, and benchmarks |
| Control plane | Authenticated loopback API, SQLite operation ledger, serialized worker, idempotency keys, metrics |
| Safety | Content hashes, `fsck`, dry-run lifecycle commands, dependency checks, and verified backup/restore |
| Operations | Systemd service, Nginx TLS template, daily backup timer, Linux CI, and privileged CRIU acceptance workflow |

## Proven on the target EC2 host

- CRIU 4.2 prerequisite and kernel checks passed.
- In-memory token survived restore; the process counter rewound and resumed.
- Captured filesystem state survived checkout and restore.
- Two restored branches shared checkpoint memory but wrote to independent private workspaces.
- Packed incremental delta restore reached first fresh write in **227 ms median** across three samples.
- Systemd service, API readiness, store audit, and offline backup timer passed.

## Architecture

```mermaid
flowchart TD
    Client["CLI or authenticated API client"] --> Service["ExecSnap control plane"]
    Service --> Ledger["SQLite operation ledger"]
    Service --> Engine["CRIU checkpoint engine"]
    Engine --> Store["Content-addressed snapshot store"]
    Engine --> Runtime["Linux process / CRIU"]
    Store --> Backup["Verified offline backup"]
```

## Requirements

- Linux with CRIU installed
- Python 3.10+
- Privileges sufficient for CRIU dump and restore
- Dedicated host or VM for production use

Check the target host first:

```bash
sudo python3 execsnap.py doctor
```

## Quick start

```bash
# Start a CRIU-compatible managed workload.
python3 execsnap.py run --checkpointable demo -- \
  python3 examples/memory_worker.py /tmp/state.json

# Create, verify, branch, and restore a checkpoint.
python3 execsnap.py checkpoint-run demo base
python3 execsnap.py verify base
python3 execsnap.py branch base experiment
python3 execsnap.py restore experiment
```

Stop the original workload before restoring when ports, PIDs, or other host resources would conflict with the restored process.

## Private workspaces

Capture application data along with a snapshot, then prepare a writable branch:

```bash
python3 execsnap.py checkpoint <PID> base --files /srv/my-app/data
python3 execsnap.py workspace base branch-a
python3 execsnap.py branch-run base branch-a --workspace branch-a
```

Each workspace is private. Filesystems with reflink support use copy-on-write clones; other filesystems use verified private copies.

## Incremental checkpoints

```bash
python3 execsnap.py checkpoint-branch branch-a generation-2-delta --incremental
python3 execsnap.py verify-delta generation-2-delta
python3 execsnap.py restore-delta generation-2-delta

python3 execsnap.py repack-delta generation-2-delta generation-2-packed
python3 execsnap.py benchmark-delta generation-2-delta --compare generation-2-packed --runs 6
```

## Single-host control plane

`execsnap_service.py` provides a loopback-only HTTP API with durable asynchronous operations.

| Endpoint | Access | Purpose |
| --- | --- | --- |
| `GET /healthz` | Local load balancer | Process health |
| `GET /readyz` | Bearer token | CRIU and writable-store readiness |
| `GET /metrics` | Bearer token | Prometheus operation and storage metrics |
| `POST /v1/operations` | Bearer token | Submit an operation |
| `GET /v1/operations/<id>` | Bearer token | Poll result and lifecycle state |

Supported operations include `checkpoint`, `restore`, `branch`, `stop`, `verify`, `fsck`, and `prune_operations`. Send an `Idempotency-Key` header with mutating requests so a retry cannot submit duplicate work.

## Deploy on a Linux host

The complete deployment and incident-response runbook is in [deploy/OPERATIONS.md](deploy/OPERATIONS.md).

```bash
sudo mkdir -p /opt/execsnap
sudo cp -a ~/execsnap/. /opt/execsnap/

sudo install -d -m 0750 /var/lib/execsnap /var/log/execsnap
sudo install -d -m 0700 /etc/execsnap
sudo sh -c 'umask 077; openssl rand -hex 32 > /etc/execsnap/api.token'

sudo cp /opt/execsnap/deploy/execsnap.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now execsnap
sudo bash /opt/execsnap/deploy/validate_host.sh --full
```

The service stays loopback-only. Use [deploy/nginx-execsnap.conf.example](deploy/nginx-execsnap.conf.example) to add TLS, rate limiting, and optional mutual TLS before exposing remote access.

## Backup and recovery

Create a verified offline backup while the service is stopped:

```bash
sudo EXECSNAP_STORE=/var/lib/execsnap \
  python3 backup_store.py /srv/execsnap-backups/execsnap-$(date +%F).tar.gz
```

Restore only into a new path, then audit it:

```bash
sudo python3 restore_backup.py /srv/execsnap-backups/execsnap-2026-11-21.tar.gz \
  /var/lib/execsnap-restored
sudo EXECSNAP_STORE=/var/lib/execsnap-restored python3 execsnap.py fsck
```

Install `execsnap-backup.service` and `execsnap-backup.timer` for daily scheduled offline backups; see the operations runbook for the exact commands.

## Snapshot lifecycle

Lifecycle operations are dry-run by default:

```bash
python3 execsnap.py delete-snapshot obsolete-release
python3 execsnap.py delete-snapshot obsolete-release --apply
python3 execsnap.py gc
python3 execsnap.py gc --apply
```

ExecSnap blocks deletion when branch or delta dependencies exist. Garbage collection removes only verified unreferenced immutable objects and refuses to run if `fsck` reports errors.

## Development

```bash
python3 -m unittest discover -s tests

# On a privileged Linux CRIU host.
sudo python3 tests/linux_smoke.py
sudo python3 tests/linux_workspace_smoke.py --ready-runs 3
```

The repository includes Linux CI across Python 3.10–3.12, a manually triggered privileged CRIU workflow, and a release package build workflow.

## Boundaries

ExecSnap targets one dedicated Linux host. CRIU compatibility is workload- and kernel-dependent: some processes, sockets, namespaces, and open file descriptors cannot be restored on every host. CRIU images may contain credentials and process memory, so protect the store, token, backups, and reverse-proxy boundary.

Multi-server storage and remote restore are the next planned architecture phase, intentionally outside the v0.1.0 single-host release.
