"""Check that CRIU restores an open file and its offset. Run as root on Linux."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

PROJECT = Path(__file__).resolve().parents[1]
OFFSET = 137
READ_SIZE = 32


def worker(root):
    state = root / "state.json"
    with (root / "input.bin").open("rb", buffering=0) as source:
        source.seek(OFFSET)
        state.write_text(json.dumps({"ready": True}))
        deadline = time.monotonic() + 30
        while not (root / "proceed").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not (root / "proceed").exists():
            return
        offset = source.tell()
        data = source.read(READ_SIZE)
        temporary = root / "result.tmp"
        temporary.write_text(json.dumps({"offset": offset, "data": data.hex(),
                                         "end_offset": source.tell()}))
        temporary.replace(root / "result.json")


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
    root = Path(tempfile.mkdtemp(prefix="execsnap-open-file-"))
    print(f"Test artifacts: {root}", flush=True)
    content = bytes(range(256)) * 2
    (root / "input.bin").write_bytes(content)
    env = dict(os.environ, EXECSNAP_STORE=str(root / "store"))

    def cli(*args):
        subprocess.run([sys.executable, str(PROJECT / "execsnap.py"), *args],
                       env=env, check=True, timeout=60)

    cli("doctor")
    process = subprocess.Popen([sys.executable, __file__, "--worker", str(root)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        wait_for(root / "state.json")
        cli("checkpoint", str(process.pid), "open-file")
        (root / "proceed").touch()
        original = wait_for(root / "result.json")
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)

    (root / "proceed").unlink()
    (root / "result.json").unlink()
    cli("restore", "open-file")
    (root / "proceed").touch()
    restored = wait_for(root / "result.json")
    expected = {"offset": OFFSET, "data": content[OFFSET:OFFSET + READ_SIZE].hex(),
                "end_offset": OFFSET + READ_SIZE}
    if original != expected or restored != expected:
        raise RuntimeError(f"incorrect open-file state: original={original}, restored={restored}")
    cli("verify", "open-file")
    print("PASS: restored file descriptor retained its offset and read expected bytes")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        worker(Path(sys.argv[2]))
    else:
        main()
