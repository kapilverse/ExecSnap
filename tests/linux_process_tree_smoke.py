"""Restore three generations, their private memory, and a pipe with queued data."""
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import time

PROJECT = Path(__file__).resolve().parents[1]


def publish(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def worker(root):
    reader, writer = os.pipe()
    child = os.fork()
    if child:
        role = "parent"
        os.close(reader)
    else:
        os.close(writer)
        child = os.fork()
        role = "child" if child else "grandchild"
        if child:
            os.close(reader)
    token = secrets.token_hex(16)
    if role == "parent":
        os.write(writer, token.encode())
    publish(root / f"{role}-ready.json", {"pid": os.getpid(), "token": token})
    deadline = time.monotonic() + 30
    while not (root / "proceed").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    if (root / "proceed").exists():
        report = {"pid": os.getpid(), "parent_pid": os.getppid(), "token": token}
        if role == "parent":
            os.write(writer, b":resumed")
            os.close(writer)
        elif role == "grandchild":
            signal.alarm(5)
            with os.fdopen(reader, "rb") as stream:
                report["message"] = stream.read().decode()
            signal.alarm(0)
        publish(root / f"{role}-result.json", report)
    if child:
        _, status = os.waitpid(child, 0)
        if os.waitstatus_to_exitcode(status) != 0:
            raise RuntimeError("descendant exited unsuccessfully")


def wait_for(path, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            time.sleep(0.02)
    raise RuntimeError(f"timed out waiting for {path}")


def main():
    if sys.platform != "linux" or os.geteuid() != 0:
        raise SystemExit("Run as root on Linux with CRIU installed")
    root = Path(tempfile.mkdtemp(prefix="execsnap-process-tree-"))
    print(f"Test artifacts: {root}", flush=True)
    env = dict(os.environ, EXECSNAP_STORE=str(root / "store"))

    def cli(*args):
        subprocess.run([sys.executable, str(PROJECT / "execsnap.py"), *args],
                       env=env, check=True, timeout=60)

    cli("doctor")
    process = subprocess.Popen([sys.executable, __file__, "--worker", str(root)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        roles = ("parent", "child", "grandchild")
        ready = {role: wait_for(root / f"{role}-ready.json") for role in roles}
        cli("checkpoint-tree", str(process.pid), "tree")
        captured = json.loads((root / "store/refs/tree").read_text())["process_tree"]
        if captured["process_count"] != 3:
            raise RuntimeError("checkpoint did not record all process generations")
        (root / "proceed").touch()
        original = {role: wait_for(root / f"{role}-result.json") for role in roles}
        if process.wait(timeout=5) != 0:
            raise RuntimeError("original parent did not exit successfully")
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)

    (root / "proceed").unlink()
    for role in roles:
        (root / f"{role}-result.json").unlink()
    cli("restore", "tree")
    (root / "proceed").touch()
    restored = {role: wait_for(root / f"{role}-result.json") for role in roles}
    for reports in (original, restored):
        for role in roles:
            for key in ("pid", "token"):
                if reports[role][key] != ready[role][key]:
                    raise RuntimeError(f"{role} lost its {key}")
        for ancestor, descendant in zip(roles, roles[1:]):
            if reports[descendant]["parent_pid"] != reports[ancestor]["pid"]:
                raise RuntimeError(f"{descendant} lost its parent")
        if reports["grandchild"]["message"] != ready["parent"]["token"] + ":resumed":
            raise RuntimeError("pipe lost its queued bytes or resumed write")
    cli("verify", "tree")
    print("PASS: three generations resumed with preserved memory, ancestry and pipe data")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        worker(Path(sys.argv[2]))
    else:
        main()
