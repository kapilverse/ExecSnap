"""Run as root on Linux: sudo python3 tests/linux_workspace_smoke.py.

Retains a private store for diagnostics. Processes stop at exit or after 90 s.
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


def wait_state(path, mode, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            state = json.loads(path.read_text())
            if state.get("mode") == mode and state.get("counter", 0) > 0:
                return state
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        time.sleep(0.05)
    raise RuntimeError(f"worker did not write {mode} at {path}")


def main():
    if sys.platform != "linux" or os.geteuid() != 0:
        raise SystemExit("Run as root on Linux")
    for binary in ("criu", "criu-ns", "nsenter", "mount"):
        if shutil.which(binary) is None:
            raise SystemExit(f"Missing prerequisite: {binary}")
    root = Path(tempfile.mkdtemp(prefix="execsnap-workspaces-"))
    store = root / "store"
    data = root / "app-data"
    data.mkdir()
    (data / "mode.txt").write_text("hold\n")
    env = dict(os.environ, EXECSNAP_STORE=str(store))
    print(f"Retained artifacts: {root}", flush=True)

    def cli(*args):
        subprocess.run([sys.executable, str(PROJECT / "execsnap.py"), *args],
                       env=env, check=True, timeout=60)

    original = subprocess.Popen([sys.executable, str(PROJECT / "examples" / "branch_worker.py"), str(data)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    branches = []
    try:
        time.sleep(0.4)
        if original.poll() is not None:
            raise RuntimeError("original worker exited before checkpoint")
        cli("checkpoint", str(original.pid), "base", "--files", str(data))
        original.terminate()
        original.wait(timeout=5)
        (data / "mode.txt").write_text("host-sentinel\n")
        base = json.loads((store / "refs" / "base").read_text())
        for name in ("a", "b"):
            cli("workspace", "base", name)
            work = store / "workspaces" / name / "data"
            (work / "mode.txt").write_text(name + "\n")
            cli("branch-run", "base", name, "--workspace", name)
            pid = json.loads((store / "runs" / f"{name}.json").read_text())["workload_pid"]
            branches.append((name, pid, os.readlink(f"/proc/{pid}/ns/pid")))
        a = wait_state(store / "workspaces/a/data/state.json", "a")
        b = wait_state(store / "workspaces/b/data/state.json", "b")
        if a["token"] != b["token"]:
            raise RuntimeError("restored branches did not preserve the same memory token")
        if (data / "state.json").exists() or (data / "mode.txt").read_text() != "host-sentinel\n":
            raise RuntimeError("branch worker wrote into the base application directory")
        a_path = store / "workspaces/a/data/state.json"
        b_path = store / "workspaces/b/data/state.json"
        before = json.loads(b_path.read_text())["counter"]
        cli("checkpoint-branch", "a", "generation-2-delta", "--incremental")
        cli("verify-delta", "generation-2-delta")
        cli("restore-delta", "generation-2-delta")
        direct, = (store / "operations").glob("restore-delta-*")
        pid = int((direct / "pid").read_text())
        branches.append(("direct", pid, os.readlink(f"/proc/{pid}/ns/pid")))
        captured_direct = wait_state(direct / "files/state.json", "a")
        (direct / "files/mode.txt").write_text("direct\n")
        direct_state = wait_state(direct / "files/state.json", "direct")
        if direct_state["token"] != a["token"] or direct_state["counter"] <= captured_direct["counter"]:
            raise RuntimeError("direct delta restore lost worker state")
        if (data / "state.json").exists() or (a_path.parent / "mode.txt").read_text().strip() != "a":
            raise RuntimeError("direct delta restore leaked workspace writes")
        print("PASS: direct delta restore resumed in its own writable workspace")
        cli("expand-checkpoint", "generation-2-delta", "generation-2")
        cli("verify", "generation-2")
        cli("workspace", "generation-2", "c")
        child = store / "workspaces/c/data"
        captured = json.loads((child / "state.json").read_text())
        if captured["mode"] != "a" or captured["counter"] < a["counter"]:
            raise RuntimeError("second checkpoint lost branch a's filesystem progress")
        (child / "mode.txt").write_text("c\n")
        cli("branch-run", "generation-2", "c", "--workspace", "c")
        pid = json.loads((store / "runs/c.json").read_text())["workload_pid"]
        branches.append(("c", pid, os.readlink(f"/proc/{pid}/ns/pid")))
        resumed = wait_state(child / "state.json", "c")
        if (resumed["token"] != a["token"] or resumed["first_counter"] not in
                (captured["counter"], captured["counter"] + 1)):
            raise RuntimeError("second restore lost the captured in-memory counter or token")
        print("PASS: second-generation restore preserved branch files, counter and token")
        cli("stop", "a")
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and json.loads(b_path.read_text())["counter"] <= before:
            time.sleep(0.1)
        if json.loads(b_path.read_text())["counter"] <= before:
            raise RuntimeError("branch b stopped progressing after branch a was stopped")
        if json.loads(a_path.read_text())["mode"] != "a":
            raise RuntimeError("branch a state changed unexpectedly")
        cli("verify", "base")
        if (store / "files" / base["files_object"] / "mode.txt").read_text() != "hold\n":
            raise RuntimeError("stored filesystem snapshot was modified")
        print("PASS: two workers share restored memory, write separate workspaces, preserve base, stop independently")
    finally:
        for _, pid, namespace in branches:
            try:
                if os.readlink(f"/proc/{pid}/ns/pid") == namespace:
                    os.kill(pid, 15)
            except (FileNotFoundError, ProcessLookupError):
                pass
        if original.poll() is None:
            original.terminate()
        original.wait(timeout=5)


if __name__ == "__main__":
    main()
