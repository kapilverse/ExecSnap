# ExecSnap single-host operations runbook

## Host boundary

Deploy ExecSnap only on a dedicated Linux host or VM. It operates CRIU and is
therefore privileged. Do not install it on a general-purpose shared machine.
The API binds only to loopback; expose it only through a TLS reverse proxy with
network allow-listing and authentication. Keep `/etc/execsnap/api.token` root
owned with mode `0600`; rotate it by replacing the file and restarting the
service.

Use `deploy/nginx-execsnap.conf.example` as the reverse-proxy starting point.
It terminates TLS, caps requests to 10 per second per source with a bounded
burst, caps concurrent connections, and forwards only to `127.0.0.1:8787`.
Replace its example hostname/certificate paths. For production operator access,
enable the provided mTLS directives and restrict the firewall to the proxy.

## Install

1. Install a supported Python and CRIU, then confirm `sudo criu --version`.
2. Copy this repository to `/opt/execsnap`; do not place the persistent store
   inside the repository.
3. Create `/var/lib/execsnap`, `/var/log/execsnap`, and `/etc/execsnap` with
   root ownership. Create a random token with `umask 077; openssl rand -hex 32
   > /etc/execsnap/api.token`.
4. Copy `deploy/execsnap.service` and `deploy/execsnap-worker.service` to `/etc/systemd/system/`, adapt their paths if
   needed, then run `systemctl daemon-reload && systemctl enable --now execsnap`.
5. Run `curl http://127.0.0.1:8787/healthz`, then call authenticated `/readyz`.
6. Before admitting an application, run `sudo python3 tests/linux_smoke.py` on
   this exact host and retain its printed diagnostics path.

## Release acceptance gate

The packaged API runs with systemd filesystem and execution restrictions. A
separate root worker reads queued requests from the same SQLite ledger, holds
the store lock, and runs CRIU in the host mount namespace. Keep the ledger,
store, application code, and both unit files writable only by trusted
administrators. Stopping the API unit also stops its worker. Both units must
use the same store and database when overriding the defaults.

Run the automated acceptance script after each deployment or CRIU/kernel
upgrade. It checks root execution, CRIU, service state, token permissions,
service health/readiness/metrics, Nginx syntax when installed, and `fsck`.
`--full` also runs the real checkpoint/restore and independent-workspace
integration suites; allow it several minutes on a dedicated host.

```bash
sudo /opt/execsnap/deploy/validate_host.sh
sudo /opt/execsnap/deploy/validate_host.sh --full
```

## Routine checks

- Poll `/healthz`; use authenticated `/readyz` for CRIU and store readiness.
- Scrape authenticated `/metrics` through the reverse proxy.
- Run `EXECSNAP_STORE=/var/lib/execsnap python3 /opt/execsnap/execsnap.py fsck`
  during a maintenance window.
- Stop the service and create an offline backup at least daily. Test restoration
  into a new path with `restore_backup.py`, then run `fsck` on the recovered
  store.
- Use `prune_operations` dry-run first; only then submit it with `apply: true`.

## Daily offline backup timer

The included timer stops the service only for the duration of a verified backup
and starts it again through an exit trap, including after a backup failure.
Archives are timestamped in `/srv/execsnap-backups` by default. Put that path
on a separate encrypted volume or mounted backup disk for real disaster
recovery; edit `EXECSNAP_BACKUP_DIR` in the service unit if needed.

```bash
sudo cp /opt/execsnap/deploy/execsnap-backup.service /etc/systemd/system/
sudo cp /opt/execsnap/deploy/execsnap-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now execsnap-backup.timer
sudo systemctl list-timers execsnap-backup.timer

# Optional: run and inspect one backup immediately.
sudo systemctl start execsnap-backup.service
sudo journalctl -u execsnap-backup.service -n 40 --no-pager
```

## Incident response

If readiness fails, stop new checkpoint/restore requests, preserve
`/var/lib/execsnap/operations` and the service log, and run `fsck` without
deleting anything. If integrity fails, restore into a new store directory from
the most recent verified backup; do not overwrite the affected store.

## Privileged CI runner

Use a disposable VM registered with the `execsnap-criu` self-hosted label. The
runner must execute jobs as root or offer passwordless `sudo`, have CRIU on
`PATH`, and permit the namespaces required by the `doctor` command. Trigger
the `Privileged CRIU integration` workflow manually after kernel, CRIU, or
ExecSnap engine changes. It runs the real memory and workspace restore suites.
