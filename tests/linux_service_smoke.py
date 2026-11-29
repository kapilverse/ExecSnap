"""Exercise a running ExecSnap service. The worker needs a shared writable directory."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

from linux_smoke import PROJECT, wait_state


def main():
    url = os.environ.get("EXECSNAP_URL", "http://127.0.0.1:8787")
    token = Path(os.environ.get("EXECSNAP_TOKEN_FILE", "/etc/execsnap/api.token")).read_text().strip()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    name = "service-test-" + uuid.uuid4().hex

    def request(path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url + path, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as response:
            return json.load(response)

    def operation(kind, **fields):
        item = request("/v1/operations", {"kind": kind, **fields})
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status = request("/v1/operations/" + item["id"])
            if status["state"] == "succeeded":
                return status["result"]
            if status["state"] == "failed":
                raise RuntimeError(f"{kind} failed: {status['error']}")
            time.sleep(0.05)
        raise TimeoutError(f"{kind} timed out")

    # PrivateTmp hides host /tmp. Use a directory visible and writable to
    # both the original worker and the service's restored worker.
    root = Path(tempfile.mkdtemp(dir=os.environ["EXECSNAP_STORE"], prefix="api-test-"))
    state = root / "state.json"
    request("/readyz")
    process = subprocess.Popen([sys.executable, str(PROJECT / "examples/memory_worker.py"), str(state)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        before = wait_state(state)
        operation("checkpoint", name=name, pid=process.pid)
        time.sleep(1)
        advanced = wait_state(state)
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)
    state.unlink()
    operation("restore", name=name)
    restored = wait_state(state)
    if restored["token"] != before["token"] or restored["counter"] >= advanced["counter"]:
        raise RuntimeError("restored worker failed memory or rewind check")
    time.sleep(0.4)
    if wait_state(state)["counter"] <= restored["counter"]:
        raise RuntimeError("restored worker stopped advancing")
    operation("verify", snapshot=name)
    print(f"PASS: authenticated API checkpoint, restore and verify ({name})")


if __name__ == "__main__":
    main()
