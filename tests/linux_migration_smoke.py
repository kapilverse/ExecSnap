"""Native migration acceptance. --destination USER@HOST uses an explicitly supplied SSH host.

Without --destination this checks separate stores on the local Linux host.
Install this same checkout on the destination at --remote-project first.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time

PROJECT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination")
    parser.add_argument("--remote-project")
    args = parser.parse_args()
    if sys.platform != "linux" or os.geteuid() != 0:
        raise SystemExit("run as root on Linux")
    if args.destination and (args.destination.startswith("-") or not args.remote_project):
        parser.error("supply an SSH destination and --remote-project")
    root = Path(tempfile.mkdtemp(prefix="execsnap-migration-"))
    print(f"Artifacts {root}", flush=True)
    data = root / "app"
    data.mkdir()
    source_store = root / "source"
    destination_store = root / "destination"
    bundle = root / "transfer.bundle"
    base_env = dict(os.environ)
    source_env = dict(base_env, EXECSNAP_STORE=str(source_store))
    remote_project = args.remote_project if args.destination else str(PROJECT)
    def local(*arguments):
        return subprocess.check_output([sys.executable, str(PROJECT / "execsnap.py"), *arguments],
                                       env=source_env, text=True, timeout=120)
    def remote_python(code, *arguments):
        command = ["python3", "-c", code, *map(str, arguments)]
        if args.destination:
            command = ["ssh", "-oBatchMode=yes", args.destination, shlex.join(command)]
        return subprocess.check_output(command, text=True, timeout=120)
    def destination(*arguments):
        code = """import os,subprocess,sys
os.environ['EXECSNAP_STORE']=sys.argv[1]
subprocess.run(['python3',sys.argv[2]+'/execsnap.py',*sys.argv[3:]],check=True)
"""
        return remote_python(code, destination_store, remote_project, *arguments)
    if args.destination:
        source_boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        destination_boot = remote_python(
            "from pathlib import Path; print(Path('/proc/sys/kernel/random/boot_id').read_text().strip())").strip()
        if source_boot == destination_boot:
            raise RuntimeError("cross-host acceptance requires a different destination boot identity")
    def remote_read(path):
        return remote_python("from pathlib import Path; import sys; print(Path(sys.argv[1]).read_text())", path)
    def wait_file(path, reader, predicate=lambda value: True):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                value = json.loads(reader(path))
                if predicate(value):
                    return value
            except (FileNotFoundError, json.JSONDecodeError, subprocess.CalledProcessError):
                pass
            time.sleep(.1)
        raise RuntimeError(f"missing fresh report at {path}")
    code = """import hashlib,json,secrets,sys,time
from pathlib import Path
root=Path(sys.argv[1])
token=secrets.token_hex(32)
for counter in range(1800):
    challenge=(root/'challenge').read_text() if (root/'challenge').exists() else ''
    report={'token':token,'counter':counter,'proof':hashlib.sha256((token+challenge).encode()).hexdigest()}
    pending=root/'state.tmp'
    pending.write_text(json.dumps(report)); pending.replace(root/'state.json')
    time.sleep(.1)
"""
    process = subprocess.Popen([sys.executable, "-c", code, str(data)], cwd="/",
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    started = False
    try:
        before = wait_file(data / "state.json", lambda path: path.read_text())
        # Stop at a sleep boundary so the supported descriptor profile is deterministic.
        time.sleep(.03)
        os.kill(process.pid, signal.SIGSTOP)
        local("migration-capture", str(process.pid), "base", "--files", str(data), "--stop-source")
        assert Path(f"/proc/{process.pid}/stat").read_bytes().rsplit(b")",1)[1].split()[0] == b"T"
        local("migration-export", "base", str(bundle))
        if args.destination:
            remote_python("from pathlib import Path; import sys; Path(sys.argv[1]).mkdir(parents=True,exist_ok=False)", data)
            subprocess.run(["scp", "-oBatchMode=yes", str(bundle), args.destination + ":" + str(bundle)], check=True)
        destination("migration-import", str(bundle))
        destination("migration-import", str(bundle))
        destination("migration-check", "base")
        destination("migration-restore", "base", "moved")
        started = True
        destination("migration-restore", "base", "moved")
        run = json.loads(remote_read(destination_store / "runs/moved.json"))
        workspace = Path(run["workspace_path"])
        challenge = os.urandom(16).hex()
        remote_python("from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.argv[2])",
                      workspace / "challenge", challenge)
        expected = hashlib.sha256((before["token"] + challenge).encode()).hexdigest()
        state = wait_file(workspace / "state.json", remote_read,
                          lambda value: value["proof"] == expected and value["counter"] > before["counter"])
        assert state["token"] == before["token"]
        destination("stop", "moved")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            statuses = json.loads(destination("status"))
            if next(row["state"] for row in statuses if row["name"] == "moved") == "stopped":
                break
            time.sleep(.1)
        else:
            raise RuntimeError("destination did not stop; source recovery forbidden")
        started = False
        local("migration-resume", "base", "--destination-stopped")
        previous = json.loads((data / "state.json").read_text())["counter"]
        wait_file(data / "state.json", lambda path: path.read_text(), lambda value: value["counter"] > previous)
        print("PASS native migration, memory challenge, repeat import/restore, source recovery",
              "over SSH to a second host" if args.destination else "between local stores")
    finally:
        if started:
            destination("stop", "moved")
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


if __name__ == "__main__":
    main()
