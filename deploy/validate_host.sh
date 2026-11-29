#!/usr/bin/env bash
# Production acceptance gate. Run as root on the dedicated Linux CRIU host.
set -euo pipefail

PROJECT_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
STORE="${EXECSNAP_STORE:-/var/lib/execsnap}"
TOKEN_FILE="${EXECSNAP_TOKEN_FILE:-/etc/execsnap/api.token}"
URL="${EXECSNAP_URL:-http://127.0.0.1:8787}"
FULL=0

if [[ "${1:-}" == "--full" ]]; then
  FULL=1
elif [[ -n "${1:-}" ]]; then
  echo "usage: sudo $0 [--full]" >&2
  exit 2
fi

require() {
  command -v "$1" >/dev/null 2>&1 || { echo "missing required command: $1" >&2; exit 1; }
}

[[ "$(id -u)" == "0" ]] || { echo "run this validation as root" >&2; exit 1; }
require python3
require curl
require criu
require systemctl

[[ -f "$TOKEN_FILE" && ! -L "$TOKEN_FILE" ]] || { echo "missing or unsafe token file: $TOKEN_FILE" >&2; exit 1; }
[[ "$(stat -c '%a' "$TOKEN_FILE")" == "600" ]] || { echo "token file must be mode 0600" >&2; exit 1; }
TOKEN="$(<"$TOKEN_FILE")"
[[ ${#TOKEN} -ge 32 ]] || { echo "token must have at least 32 characters" >&2; exit 1; }

systemctl is-active --quiet execsnap
criu --version
EXECSNAP_STORE="$STORE" python3 "$PROJECT_DIR/execsnap.py" doctor
EXECSNAP_STORE="$STORE" python3 "$PROJECT_DIR/execsnap.py" fsck

curl --fail --silent --show-error "$URL/healthz" >/dev/null
curl --fail --silent --show-error -H "Authorization: Bearer $TOKEN" "$URL/readyz" >/dev/null
curl --fail --silent --show-error -H "Authorization: Bearer $TOKEN" "$URL/metrics" | grep -q '^execsnap_operations'

if command -v nginx >/dev/null 2>&1; then
  nginx -t
fi

if [[ "$FULL" == "1" ]]; then
  EXECSNAP_STORE="$STORE" EXECSNAP_TOKEN_FILE="$TOKEN_FILE" EXECSNAP_URL="$URL" \
    python3 "$PROJECT_DIR/tests/linux_service_smoke.py"
  python3 "$PROJECT_DIR/tests/linux_smoke.py"
  python3 "$PROJECT_DIR/tests/linux_threads_smoke.py"
  python3 "$PROJECT_DIR/tests/linux_open_file_smoke.py"
  python3 "$PROJECT_DIR/tests/linux_process_tree_smoke.py"
  python3 "$PROJECT_DIR/tests/linux_tcp_smoke.py"
  python3 "$PROJECT_DIR/tests/linux_branch_smoke.py"
  python3 "$PROJECT_DIR/tests/linux_workspace_smoke.py" --ready-runs 3
fi

echo "PASS: ExecSnap host acceptance validation completed"
