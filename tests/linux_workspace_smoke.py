"""Run as root on Linux: sudo python3 tests/linux_workspace_smoke.py.

Retains a private store for diagnostics. Processes stop at exit or after 90 s.
"""
import json
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import statistics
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


def time_direct_restore(store, env, delta, baseline, branches):
    """Measure from before spawning the CLI to observing a new atomic report."""
    ops = store / "operations"
    existing = set(ops.glob("restore-delta-*"))
    direct = None
    elapsed = None
    start = time.perf_counter_ns()
    with subprocess.Popen([sys.executable, str(PROJECT / "execsnap.py"),
                           "restore-delta", delta, "--trace"], env=env) as cli_process:
        try:
            while time.perf_counter_ns() - start < 60_000_000_000:
                if cli_process.poll() not in (None, 0):
                    raise RuntimeError(f"restore-delta failed: {cli_process.returncode}")
                if direct is None:
                    fresh = set(ops.glob("restore-delta-*")) - existing
                    if fresh:
                        direct, = fresh  # This test owns its temporary store.
                if direct is not None:
                    try:
                        state = json.loads((direct / "files/state.json").read_text())
                    except (FileNotFoundError, json.JSONDecodeError):
                        state = {}
                    if (state.get("token") == baseline["token"] and
                            state.get("mode") == baseline["mode"] and
                            state.get("counter", 0) > baseline["counter"]):
                        elapsed = (time.perf_counter_ns() - start) / 1e6
                        break
                time.sleep(0.002)
            if elapsed is None:
                raise RuntimeError("timed out waiting for a fresh restored worker write")
            if cli_process.wait(timeout=15) != 0:
                raise RuntimeError("restore command failed after worker wrote state")
        finally:
            if cli_process.poll() is None:
                cli_process.terminate()
            if direct is not None and (direct / "pid").is_file():
                pid = int((direct / "pid").read_text())
                branches.append(("direct", pid, os.readlink(f"/proc/{pid}/ns/pid")))
    trace = json.loads((direct / "timing.json").read_text())
    launch_at = (trace["launch_start_ns"] - start) / 1e6
    launch_return = (trace["launch_return_ns"] - start) / 1e6
    if elapsed < launch_at:
        raise RuntimeError("observed fresh write before restore launch")
    stages = trace["verification_and_reconstruction_ms"]
    return direct, {
        "cli_startup_ms": (trace["handler_enter_ns"] - start) / 1e6,
        "parent_verify_ms": stages["parent_verify_ms"],
        "reconstruct_ms": stages["reconstruct_ms"],
        "child_verify_ms": stages["child_verify_ms"],
        "parent_file_copies": stages["parent_file_copies"],
        "archive_layout": stages["archive_layout"],
        "launch_at_ms": launch_at,
        "launch_to_fresh_write_ms": elapsed - launch_at,
        "launch_call_ms": launch_return - launch_at,
        "fresh_write_at_ms": elapsed,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ready-runs", type=int, default=3)
    args = parser.parse_args()
    if args.ready_runs < 1:
        parser.error("--ready-runs must be positive")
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
        cli("checkpoint-branch", "a", "generation-2-delta", "--incremental")
        cli("verify-delta", "generation-2-delta")
        cli("expand-checkpoint", "generation-2-delta", "generation-2")
        revision = json.loads((store / "refs/generation-2").read_text())
        baseline = json.loads((store / "files" / revision["files_object"] / "state.json").read_text())
        samples = []
        for index in range(args.ready_runs):
            direct, sample = time_direct_restore(store, env, "generation-2-delta", baseline, branches)
            samples.append(sample)
            if index + 1 < args.ready_runs:
                _, pid, namespace = branches[-1]
                if os.readlink(f"/proc/{pid}/ns/pid") == namespace:
                    os.kill(pid, 15)
        elapsed_samples = [sample["fresh_write_at_ms"] for sample in samples]
        print(json.dumps({"restore_to_fresh_write_ms": elapsed_samples, "paired_samples": samples,
                          "median_restore_to_fresh_write_ms": statistics.median(elapsed_samples),
                          "observer_poll_interval_ms": 2}), flush=True)
        captured_direct = wait_state(direct / "files/state.json", "a")
        (direct / "files/mode.txt").write_text("direct\n")
        direct_state = wait_state(direct / "files/state.json", "direct")
        if direct_state["token"] != a["token"] or direct_state["counter"] <= captured_direct["counter"]:
            raise RuntimeError("direct delta restore lost worker state")
        if (data / "state.json").exists() or (a_path.parent / "mode.txt").read_text().strip() != "a":
            raise RuntimeError("direct delta restore leaked workspace writes")
        print("PASS: direct delta restore resumed in its own writable workspace")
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
        before = json.loads(b_path.read_text())["counter"]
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
