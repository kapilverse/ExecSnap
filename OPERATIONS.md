# Coordinator operations and acceptance

## Current boundary

The coordinator uses a local SQLite database. Its owner lock permits local
process standby only. Do not put the database on a shared network filesystem
or run independent copies behind a load balancer: neither is replicated HA.
For replicated authority use the opt-in etcd backend described in
[PHASE11_12.md](PHASE11_12.md). Never load-balance independent SQLite files.
Docker is excluded from the current work.

## Resource limits

`coordinator_api.py --max-connections 128` bounds simultaneous request workers.
Excess connections are closed, including TLS connections before handshake.
Socket inactivity is limited to ten seconds, with a thirty-second total socket
deadline. Replicated mode defaults to eight workers. The socket deadline does
not cancel a database operation already in flight: reconcile uncertain results
using request keys. Deploy ingress per-client limits. Keep heartbeat traffic protected
from administrative load. Tune the limit using the actual agent count.

## Backup and recovery

Create a new protected destination for each backup:

```bash
python3 coordinator_backup.py /var/lib/execsnap/control.db /secure/backups/control-001.db
```

The command takes an online SQLite snapshot and checks integrity and cluster
identity. It refuses to overwrite files. Back up node checkpoint stores
separately; the coordinator backup does not contain process memory or files.

Before restoring an older coordinator database, stop all coordinator instances,
disable automatic restarts, and positively establish that all prior executions
have stopped on every agent. An unreachable agent is not proof of termination.
Retain the old database and its WAL files for investigation. Restore into a new
directory, preserve credential protection, and point the service at that path.
Never overlay a database while its service is running. Reconcile node ownership,
checkpoint identities and any incomplete group operations before accepting work.
An offline restore is disaster recovery, not automatic failover.

## Monitoring and incident response

Probe `/healthz` for process liveness and `/readyz` for database readiness.
Alert on persistent readiness failures, heartbeat loss, jobs stuck in `unknown`,
incomplete checkpoint/recovery groups, backup failures and low disk capacity.
Do not automatically release ownership of unknown jobs. Confirm termination
before fencing. Keep authenticated APIs private and use TLS for remote access.
Preserve logs without recording bearer tokens or checkpoint memory contents.

## Required HA acceptance

A future replicated backend must make scheduling, ownership, group transitions
and fencing decisions atomic in the same strongly consistent authority. An
external leader lock alone does not fence writes to independent SQLite copies.
Require tests with three independent voting hosts: leader loss, quorum loss,
isolated old leader returning, delayed requests, process suspension, restart
during checkpoint preparation and recovery release. Minority partitions must
fail closed and never acknowledge uncommitted state. Verify client retry
idempotency and monotonic fencing across leadership changes.

## Reproducible checks

```bash
python3 -m unittest discover -s tests -q
python3 tests/storage_stress.py --workers 8 --rounds 100
```

The supplied Linux/EC2 report records native branching, storage VM ENOSPC and
power-cut tests, and cross-host workflows as passing. Those external results
are not reruns in this checkout. Production acceptance still requires bounded
resource load/soak measurements, restore drills, dependency/security review,
credential rotation, upgrade tests and target-environment monitoring exercises.
