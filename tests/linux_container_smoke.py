"""Native Docker/CRIU acceptance. Run as root on a disposable Linux Docker host.

Requires an already installed Python image. No image is pulled automatically.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
import container_runtime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="local Python image without volumes")
    args = parser.parse_args()
    container_runtime.daemon()
    root = Path(tempfile.mkdtemp(prefix="execsnap-container-test-"))
    print(f"Retained diagnostics: {root}", flush=True)
    env = dict(os.environ, EXECSNAP_STORE=str(root / "store"))
    prefix = "execsnap-test-" + uuid.uuid4().hex[:10]
    names = [prefix, prefix + "-copy"]

    def cli(*args):
        return subprocess.check_output([sys.executable, str(PROJECT / "execsnap.py"), *args],
                                       env=env, text=True, timeout=180)

    worker = """
import json, os, secrets, time
from pathlib import Path
role = "child" if os.fork() == 0 else "parent"
token = secrets.token_hex(16)
path = Path("/tmp/" + role + ".json")
for counter in range(600):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"token":token, "counter":counter}))
    temporary.replace(path)
    time.sleep(0.1)
"""
    def state(container, role):
        result = container_runtime.docker("exec", container, "cat", "/tmp/" + role + ".json")
        return json.loads(result)

    try:
        cli("container-run", names[0], args.image, "--", "python3", "-c", worker)
        deadline = time.monotonic() + 15
        while True:
            try:
                before = {role: state(names[0], role) for role in ("parent", "child")}
                break
            except (subprocess.CalledProcessError, RuntimeError, json.JSONDecodeError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        # Ensure docker exec has exited before checkpointing the two-task workload.
        cli("container-checkpoint", names[0], "base")
        assert not container_runtime.inspect(names[0])["State"]["Running"]
        cli("verify", "base")
        cli("container-restore", "base", names[1])
        time.sleep(0.5)
        for role in ("parent", "child"):
            after = state(names[1], role)
            assert after["token"] == before[role]["token"], "memory token changed"
            assert after["counter"] > before[role]["counter"], "counter did not progress"
        cli("container-checkpoint", names[1], "child-revision")
        revision = json.loads((root / "store/refs/child-revision").read_text())
        assert revision["branched_from"] == "base", "container lineage missing"
        cli("verify", "child-revision")
        cli("fsck")
        print("PASS: native container process-tree memory and filesystem checkpoint/restore")
    finally:
        for name in names:
            subprocess.run(["docker", "--host", container_runtime.HOST, "rm", "-f", name],
                           check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
