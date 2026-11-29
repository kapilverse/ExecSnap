"""Live CRIU test for restoring multiple threads. Run as root on Linux."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time

PROJECT = Path(__file__).resolve().parents[1]


def worker(state):
    token = secrets.token_hex(16)
    counters = [0, 0, 0]
    lock = threading.Lock()
    deadline = time.monotonic() + 30

    def count(index):
        while time.monotonic() < deadline:
            with lock:
                counters[index] += 1
            time.sleep(0.01)

    threads = [threading.Thread(target=count, args=(i,)) for i in range(3)]
    for thread in threads:
        thread.start()
    while time.monotonic() < deadline:
        with lock:
            report = {"token": token, "counters": counters.copy()}
        temporary = state.with_suffix(".tmp")
        temporary.write_text(json.dumps(report))
        temporary.replace(state)
        time.sleep(0.05)
    for thread in threads:
        thread.join()


def wait_state(path, predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            state = json.loads(path.read_text())
            if predicate(state):
                return state
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        time.sleep(0.05)
    raise RuntimeError(f"timed out waiting for worker state: {path}")


def main():
    if sys.platform != "linux" or os.geteuid() != 0:
        raise SystemExit("Run as root on Linux with CRIU installed")
    root = Path(tempfile.mkdtemp(prefix="execsnap-threads-"))
    print(f"Test artifacts: {root}", flush=True)
    state = root / "state.json"
    env = dict(os.environ, EXECSNAP_STORE=str(root / "store"))

    def cli(*args):
        subprocess.run([sys.executable, str(PROJECT / "execsnap.py"), *args],
                       env=env, check=True, timeout=60)

    cli("doctor")
    process = subprocess.Popen([sys.executable, __file__, "--worker", str(state)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        before = wait_state(state, lambda s: min(s["counters"]) > 0)
        cli("checkpoint", str(process.pid), "threads")
        checkpoint_report = wait_state(state, lambda s: True)
        advanced = wait_state(state, lambda s: all(
            a >= b + 100 for a, b in zip(s["counters"], checkpoint_report["counters"])))
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)

    state.unlink()
    cli("restore", "threads")
    restored = wait_state(state, lambda s: True)
    if restored["token"] != before["token"]:
        raise RuntimeError("restored memory token changed")
    if not all(a < b for a, b in zip(restored["counters"], advanced["counters"])):
        raise RuntimeError("thread counters did not rewind")
    wait_state(state, lambda s: all(
        a > b for a, b in zip(s["counters"], restored["counters"])))
    cli("verify", "threads")
    print("PASS: all thread counters rewound and resumed; memory token preserved")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        worker(Path(sys.argv[2]))
    else:
        main()
