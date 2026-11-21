"""Explicit integration test: sudo python3 tests/linux_smoke.py.

Uses a unique temporary directory; retains diagnostics. The restored worker
exits on its own within 20 seconds of execution, including on test failure.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

PROJECT = Path(__file__).resolve().parents[1]


def wait_state(path, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            time.sleep(0.02)
    raise RuntimeError("worker did not publish state before timeout")


def main():
    if sys.platform != "linux":
        raise SystemExit("Linux with CRIU is required; integration test was not run")
    root = Path(tempfile.mkdtemp(prefix="execsnap-smoke-"))
    env = dict(os.environ, EXECSNAP_STORE=str(root / "store"))
    print(f"Smoke test artifacts: {root}", flush=True)

    def cli(*args):
        subprocess.run([sys.executable, str(PROJECT / "execsnap.py"), *args],
                       env=env, check=True, timeout=60)

    cli("doctor")
    state = root / "state.json"
    data_dir = root / "app-data"
    data_dir.mkdir()
    (data_dir / "settings.txt").write_text("checkpoint configuration\n")
    process = subprocess.Popen(
        [sys.executable, str(PROJECT / "examples" / "memory_worker.py"), str(state)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        before = wait_state(state)
        cli("checkpoint", str(process.pid), "base", "--files", str(data_dir))
        at_checkpoint = wait_state(state)
        (data_dir / "settings.txt").write_text("changed after checkpoint\n")
        time.sleep(1)
        advanced = wait_state(state)
        if advanced["counter"] <= at_checkpoint["counter"]:
            raise RuntimeError("original worker did not progress")
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)
    # A fresh report must come from the restored process, not stale disk state.
    state.unlink()
    cli("branch", "base", "experiment")
    checkout = root / "checked-out"
    cli("checkout", "experiment", str(checkout))
    if (checkout / "settings.txt").read_text() != "checkpoint configuration\n":
        raise RuntimeError("filesystem checkout did not preserve checkpoint contents")
    cli("restore", "experiment")
    restored = wait_state(state)
    if restored["token"] != before["token"]:
        raise RuntimeError("in-memory token was not preserved")
    if restored["counter"] >= advanced["counter"]:
        raise RuntimeError("counter did not rewind (or restore observation was too slow)")
    time.sleep(0.3)
    if wait_state(state)["counter"] <= restored["counter"]:
        raise RuntimeError("restored worker is not progressing")
    cli("verify", "base")
    print("PASS: memory token preserved, counter rewound, execution resumed, filesystem checkout preserved")
    print("Restored worker exits automatically within 20 seconds; artifacts are retained.")


if __name__ == "__main__":
    main()
