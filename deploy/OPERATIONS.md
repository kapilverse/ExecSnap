# ExecSnap single-host operations runbook

## Host boundary

Deploy ExecSnap only on a dedicated Linux host or VM. It operates CRIU and is
therefore privileged. Do not install it on a general-purpose shared machine.
The API binds only to loopback; expose it only through a TLS reverse proxy with
network allow-listing and authentication. Keep `/etc/execsnap/api.token` root
owned with mode `0600`; rotate it by replacing the file and restarting the
service.

## Install

1. Install a supported Python and CRIU, then confirm `sudo criu --version`.
2. Copy this repository to `/opt/execsnap`; do not place the persistent store
   inside the repository.
3. Create `/var/lib/execsnap`, `/var/log/execsnap`, and `/etc/execsnap` with
   root ownership. Create a random token with `umask 077; openssl rand -hex 32
   > /etc/execsnap/api.token`.
4. Copy `deploy/execsnap.service` to `/etc/systemd/system/`, adapt its paths if
   needed, then run `systemctl daemon-reload && systemctl enable --now execsnap`.
5. Run `curl http://127.0.0.1:8787/healthz`, then call authenticated `/readyz`.
6. Before admitting an application, run `sudo python3 tests/linux_smoke.py` on
   this exact host and retain its printed diagnostics path.

## Routine checks

- Poll `/healthz`; use authenticated `/readyz` for CRIU and store readiness.
- Scrape authenticated `/metrics` through the reverse proxy.
- Run `EXECSNAP_STORE=/var/lib/execsnap python3 /opt/execsnap/execsnap.py fsck`
  during a maintenance window.
- Stop the service and create an offline backup at least daily. Test restoration
  into a new path with `restore_backup.py`, then run `fsck` on the recovered
  store.
- Use `prune_operations` dry-run first; only then submit it with `apply: true`.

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
