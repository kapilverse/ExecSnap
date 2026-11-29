"""Phase 3 integration. Default backend is native CRIU. --fixture tests namespace plumbing only."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from linux_workspace_smoke import PROJECT, wait_state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", action="store_true")
    fixture = parser.parse_args().fixture
    if sys.platform != "linux" or os.geteuid() != 0:
        raise SystemExit("requires root on Linux")
    if not fixture and not shutil.which("criu"):
        raise SystemExit("requires criu for native integration")
    root = Path(tempfile.mkdtemp(prefix="execsnap-phase3-"))
    print(f"Diagnostics: {root}", flush=True)
    store, data = root / "store", root / "app"
    data.mkdir()
    (data / "mode.txt").write_text("hold")
    env = dict(os.environ, EXECSNAP_STORE=str(store))
    worker = PROJECT / "examples" / "branch_worker.py"
    cli_cmd = [sys.executable, str(PROJECT / "execsnap.py")]

    def cli(*args):
        return subprocess.check_output([*cli_cmd, *args], env=env, text=True, timeout=90)

    original = None
    started = []
    try:
        if fixture:
            # Fake only the image backend. The supervisor, mounts, signals and namespaces are real.
            sys.path.insert(0, str(PROJECT))
            import execsnap
            execsnap.ROOT = store
            images = root / "images"
            images.mkdir()
            (images / "inventory.img").write_bytes(b"test fixture")
            key = execsnap.digest(images)
            (store / "objects").mkdir(parents=True)
            images.rename(store / "objects" / key)
            execsnap.publish_ref("base", {"object": key, "files_object": execsnap.capture_files(data),
                                         "files_source": str(data)})
            backend = root / "criu"
            backend.write_text("""#!/usr/bin/python3
import os, sys, signal, subprocess
from pathlib import Path
if sys.argv[1] == 'dump':
    target = Path(sys.argv[sys.argv.index('-D') + 1])
    (target / 'inventory.img').write_bytes(b'fixture child')
    hook = sys.argv[sys.argv.index('--action-script') + 1]
    subprocess.run([hook], env=dict(os.environ, CRTOOLS_SCRIPT_ACTION='post-dump'), check=True)
    sys.exit(0)
pid = os.fork()
if pid == 0:
    os.dup2(0, 1)
    os.dup2(0, 2)
    if os.environ.get('BAD_FD'):
        fd = os.open('/etc/hosts', os.O_RDONLY)
    os.kill(os.getpid(), signal.SIGSTOP)
    os.execv(sys.executable, [sys.executable, os.environ['WORKER'], os.environ['DATA']])
os.waitpid(pid, os.WUNTRACED)
Path(sys.argv[sys.argv.index('--pidfile') + 1]).write_text(str(pid))
""")
            backend.chmod(0o755)
            env.update(PATH=str(root) + ":" + env["PATH"], WORKER=str(worker), DATA=str(data))
            cli("fork", "base", "unsupported")
            env["BAD_FD"] = "1"
            try:
                cli("start", "unsupported")
            except subprocess.CalledProcessError:
                failed = json.loads((store / "runs/unsupported.json").read_text())
                assert failed["state"] == "failed"
                log = Path(failed["workspace_path"]).parent / "supervisor.log"
                assert "unsupported restored file descriptor" in log.read_text()
            else:
                raise AssertionError("restored external descriptor was accepted")
            del env["BAD_FD"]
        else:
            cli("doctor")
            original = subprocess.Popen([sys.executable, str(worker), str(data)], stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            (data / "mode.txt").write_text("original")
            baseline = wait_state(data / "state.json", "original")
            (data / "mode.txt").write_text("hold")
            time.sleep(0.3)
            cli("checkpoint", str(original.pid), "base", "--branch-files", str(data))
        host_state = (data / "state.json").read_bytes() if (data / "state.json").exists() else None
        records = {}
        for name in ("a", "b"):
            cli("fork", "base", name)
            if fixture and name == "a":
                processes = [subprocess.Popen([*cli_cmd, "start", name], env=env) for _ in range(2)]
                outcomes = [process.wait(timeout=90) for process in processes]
                assert sorted(outcomes) == [0, 1], outcomes
            else:
                cli("start", name)
            started.append(name)
            record = records[name] = json.loads((store / f"runs/{name}.json").read_text())
            private = Path(record["workspace_path"])
            (private / "mode.txt").write_text(name)
            state = wait_state(private / "state.json", name)
            if not fixture:
                assert state["token"] == baseline["token"]
        for ns in ("pid_ns", "mount_ns"):
            assert records["a"]["identity"][ns] != records["b"]["identity"][ns]
        cli("checkpoint-branch", "a", "a-next")
        revision = json.loads((store / "refs/a-next").read_text())
        assert revision["branched_from"] == "a"
        assert (store / "files" / revision["files_object"] / "mode.txt").read_text() == "a"
        cli("verify", "a-next")
        cli("fork", "a-next", "grandchild")
        cli("start", "grandchild")
        started.append("grandchild")
        child = json.loads((store / "runs/grandchild.json").read_text())
        child_dir = Path(child["workspace_path"])
        (child_dir / "mode.txt").write_text("grandchild")
        evolved = wait_state(child_dir / "state.json", "grandchild")
        if not fixture:
            assert evolved["token"] == baseline["token"]
            saved = json.loads((store / "files" / revision["files_object"] / "state.json").read_text())
            assert evolved["counter"] > saved["counter"]
        cli("stop", "a")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            states = {r["name"]: r["state"] for r in json.loads(cli("status"))}
            if states["a"] == "stopped":
                break
        assert states["a"] == "stopped" and states["b"] == "running"
        private_b = Path(records["b"]["workspace_path"])
        (private_b / "mode.txt").write_text("survivor")
        wait_state(private_b / "state.json", "survivor")
        assert (data / "mode.txt").read_text() == "hold"
        assert ((data / "state.json").read_bytes() if (data / "state.json").exists() else None) == host_state
        cli("verify", "base")
        print("PASS:", "fixture backend" if fixture else "native CRIU")
    finally:
        for name in started:
            cli("stop", name)
        if original is not None:
            original.terminate()
            original.wait(timeout=5)


if __name__ == "__main__":
    main()
