#!/usr/bin/env bash
# Offline backup runner for the single-host service. Called by systemd.
set -euo pipefail

PROJECT_DIR="${EXECSNAP_PROJECT_DIR:-/opt/execsnap}"
STORE="${EXECSNAP_STORE:-/var/lib/execsnap}"
BACKUP_DIR="${EXECSNAP_BACKUP_DIR:-/srv/execsnap-backups}"
WAS_ACTIVE=0

if systemctl is-active --quiet execsnap.service; then
  WAS_ACTIVE=1
  systemctl stop execsnap.service
fi

restart_service() {
  if [[ "$WAS_ACTIVE" == "1" ]]; then
    systemctl start execsnap.service
  fi
}
trap restart_service EXIT

install -d -m 0700 "$BACKUP_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
ARCHIVE="$BACKUP_DIR/execsnap-$STAMP.tar.gz"

EXECSNAP_STORE="$STORE" /usr/bin/python3 "$PROJECT_DIR/backup_store.py" "$ARCHIVE"
tar -tzf "$ARCHIVE" >/dev/null
echo "ExecSnap offline backup completed: $ARCHIVE"
