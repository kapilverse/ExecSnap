"""Native pre-copy and shared-delta restore acceptance on Linux."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

PROJECT = Path(__file__).resolve().parents[1]


def main():
    root = Path(tempfile.mkdtemp(prefix="execsnap-incremental-"))
    print(f"Diagnostics {root}", flush=True)
    data = root / "data"
    data.mkdir()
    env = dict(os.environ, EXECSNAP_STORE=str(root / "store"))
    def cli(*args):
        subprocess.run([sys.executable, str(PROJECT / "execsnap.py"), *args],
                       check=True, env=env, timeout=90)
    def state():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                return json.loads((data / "state.json").read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                time.sleep(0.02)
        raise RuntimeError("worker did not publish")
    code = """import json,secrets,sys,time
from pathlib import Path
token=secrets.token_hex(16)
memory=bytearray(8*1024*1024)
data=Path(sys.argv[1])
for counter in range(600):
    memory[counter%len(memory)]=counter%256
    pending=data/'state.tmp'
    pending.write_text(json.dumps({'token':token,'counter':counter}))
    pending.replace(data/'state.json')
    time.sleep(.1)
"""
    process = subprocess.Popen([sys.executable, "-c", code, str(data)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        before = state()
        cli("checkpoint", str(process.pid), "base", "--branch-files", str(data), "--pre-dump-rounds", "2")
        time.sleep(.3)
        cli("checkpoint", str(process.pid), "next", "--branch-files", str(data), "--parent", "base",
            "--pre-dump-rounds", "1")
        cli("repack-delta", "next", "shared-a", "--shared-blocks")
        blocks = list((root / "store/blocks").iterdir())
        cli("repack-delta", "next", "shared-b", "--shared-blocks")
        assert {p.name for p in blocks} == {p.name for p in (root / "store/blocks").iterdir()}
        cli("verify-delta", "shared-a")
        cli("expand-checkpoint", "shared-b", "revision")
    finally:
        process.terminate()
        process.wait(timeout=5)
    (data / "state.json").unlink()
    cli("restore", "revision")
    resumed = state()
    assert resumed["token"] == before["token"]
    time.sleep(.2)
    assert state()["counter"] > resumed["counter"]
    cli("fsck")
    print("PASS native pre-copy, shared delta blocks, reconstruction, and resumed memory")


if __name__ == "__main__":
    main()
