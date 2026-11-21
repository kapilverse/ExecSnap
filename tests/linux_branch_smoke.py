"""Run explicitly with sudo python3 tests/linux_branch_smoke.py.

Checks concurrent PID/mount namespaces, not filesystem or network isolation.
Uses a private store and finite workloads; retains diagnostics on failure.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

PROJECT = Path(__file__).resolve().parents[1]


def main():
    if sys.platform != "linux" or os.geteuid() != 0:
        raise SystemExit("Run this integration test as root on Linux")
    for binary in ("criu", "criu-ns", "sleep"):
        if not shutil.which(binary):
            raise SystemExit(f"Missing prerequisite: {binary}")
    root = Path(tempfile.mkdtemp(prefix="execsnap-branches-"))
    store = root / "store"
    env = dict(os.environ, EXECSNAP_STORE=str(store))
    print(f"Retained test artifacts: {root}", flush=True)

    def cli(*args):
        subprocess.run([sys.executable, str(PROJECT / "execsnap.py"), *args],
                       env=env, check=True, timeout=60)

    def namespace(pid, kind):
        return os.readlink(f"/proc/{pid}/ns/{kind}")

    def running(pid):
        try:
            # comm may contain spaces and parentheses; fields after its final
            # closing parenthesis begin with the process state.
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
        except FileNotFoundError:
            return False

    cli("doctor")
    original = subprocess.Popen([shutil.which("sleep"), "90"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    handles = []
    try:
        cli("checkpoint", str(original.pid), "base")
        for name in ("a", "b"):
            cli("branch-run", "base", name)
            data = json.loads((store / "runs" / f"{name}.json").read_text())
            pid = data["workload_pid"]
            handles.append((pid, namespace(pid, "pid")))
        pids = [original.pid] + [pid for pid, _ in handles]
        if len(set(pids)) != 3 or not all(running(pid) for pid in pids):
            raise RuntimeError("Original and both branches must coexist")
        for kind in ("pid", "mnt"):
            if len({namespace(pid, kind) for pid in pids}) != 3:
                raise RuntimeError(f"Branches do not have distinct {kind} namespaces")
        cli("stop", "a")
        deadline = time.monotonic() + 5
        while running(pids[1]) and time.monotonic() < deadline:
            time.sleep(0.05)
        if running(pids[1]) or not running(pids[2]) or original.poll() is not None:
            raise RuntimeError("Stopping branch a did not preserve branch b and original")
        cli("verify", "base")
        print("PASS: concurrent restores, distinct PID/mount namespaces, independent stop, intact snapshot")
    finally:
        # Verify namespace identity before signalling: a recycled PID must
        # never cause cleanup to signal an unrelated host process.
        for pid, expected in handles:
            try:
                if namespace(pid, "pid") == expected:
                    os.kill(pid, 15)
            except ProcessLookupError:
                pass
            except FileNotFoundError:
                pass
        if original.poll() is None:
            original.terminate()
        original.wait(timeout=5)


if __name__ == "__main__":
    main()
