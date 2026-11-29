"""Native two-agent coordinator acceptance on one Linux host.

Uses separate stores and agents. A source process stays stopped until cleanup.
Requires root, CRIU and util-linux. Keeps diagnostic stores under the printed path.
"""
import argparse
import json
import shlex
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from cluster_cli import create_token
from coordinator_api import Client
from coordination import snapshot_identity
import branch_runtime


def wait_for(action, predicate=lambda value: bool(value), timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = action()
            if predicate(value):
                return value
        except (OSError, ValueError, RuntimeError):
            pass
        time.sleep(.1)
    raise RuntimeError("timed out waiting for coordinated execution")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remote-node")
    parser.add_argument("--remote-project")
    args = parser.parse_args()
    if args.remote_node and (args.remote_node.startswith("-") or not args.remote_project):
        parser.error("supply an SSH node and --remote-project")
    if sys.platform != "linux" or os.geteuid() != 0:
        raise SystemExit("run as root on Linux with CRIU installed")
    root = Path(tempfile.mkdtemp(prefix="execsnap-cluster-"))
    print(f"Diagnostics {root}", flush=True)
    create_token(root / "admin.token")
    for node in ("a", "b"):
        create_token(root / (node + ".token"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    client = Client(url, (root / "admin.token").read_text().strip(), timeout=1)
    children = []
    logs = []

    def spawn(command, name):
        log = (root / (name + ".log")).open("ab")
        logs.append(log)
        process = subprocess.Popen(command, cwd=PROJECT, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        children.append(process)
        return process

    def remote_python(code, *arguments):
        command = ["python3", "-c", code, *map(str, arguments)]
        return subprocess.check_output(["ssh", "-oBatchMode=yes", args.remote_node, shlex.join(command)],
                                       text=True, timeout=90)

    def read_node(node, path):
        if node == "b" and args.remote_node:
            return remote_python("from pathlib import Path; import sys; print(Path(sys.argv[1]).read_text())", path)
        return Path(path).read_text()

    def cli(store, *arguments):
        return subprocess.check_output([sys.executable, str(PROJECT / "execsnap.py"), *arguments],
                                       env=dict(os.environ, EXECSNAP_STORE=str(store)), text=True, timeout=90)

    command = [sys.executable, str(PROJECT / "coordinator_api.py"), "--database", str(root / "cluster.db"),
               "--token-file", str(root / "admin.token"), "--port", str(port), "--lease-seconds", "6"]
    coordinator = spawn(command, "coordinator")
    source = None
    try:
        wait_for(lambda: client.request("GET", "/v1/nodes"))
        for node in ("a", "b"):
            client.request("POST", "/v1/nodes", {"node": node, "token": (root / (node + ".token")).read_text().strip(),
                                                "capacity": 1, "labels": {"zone": node}})
        data = root / "data"
        data.mkdir()
        worker = """import json,secrets,sys,time
from pathlib import Path
token=secrets.token_hex(16); root=Path(sys.argv[1])
for counter in range(1800):
    pending=root/'state.tmp'
    pending.write_text(json.dumps({'token':token,'counter':counter}))
    pending.replace(root/'state.json')
    time.sleep(.1)
"""
        source = subprocess.Popen([sys.executable, "-c", worker, str(data)], cwd="/",
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, start_new_session=True)
        before = wait_for(lambda: json.loads((data / "state.json").read_text()))
        time.sleep(.03)
        os.kill(source.pid, signal.SIGSTOP)
        cli(root / "source", "migration-capture", str(source.pid), "base", "--files", str(data), "--stop-source")
        cli(root / "source", "migration-export", "base", str(root / "transfer.bundle"))
        ref = json.loads((root / "source/refs/base").read_text())
        identity = snapshot_identity(ref)
        agents = {}
        if args.remote_node:
            boot = remote_python("from pathlib import Path; print(Path('/proc/sys/kernel/random/boot_id').read_text().strip())").strip()
            assert boot != Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            remote_python("from pathlib import Path; import sys; Path(sys.argv[1]).mkdir(parents=True,exist_ok=False)", data)
            for file in ("transfer.bundle", "b.token"):
                subprocess.run(["scp", "-q", "-oBatchMode=yes", str(root / file),
                                args.remote_node + ":" + str(root / file)], check=True)
            remote_python("from pathlib import Path; import sys; Path(sys.argv[1]).chmod(0o600)", root / "b.token")
            # The remote agent uses a loopback-only SSH reverse tunnel.
            spawn(["ssh", "-N", "-oBatchMode=yes", "-oExitOnForwardFailure=yes", "-R",
                   f"127.0.0.1:{port}:127.0.0.1:{port}", args.remote_node], "tunnel")
        for node in ("a", "b"):
            store = root / node
            if node == "b" and args.remote_node:
                remote_python(
                    "import os,subprocess,sys; os.environ['EXECSNAP_STORE']=sys.argv[1]; "
                    "subprocess.run(['python3',sys.argv[2]+'/execsnap.py','migration-import',sys.argv[3]],check=True)",
                    store, args.remote_project, root / "transfer.bundle")
                command_agent = ["python3", args.remote_project + "/node_agent.py", "--node", node,
                                 "--coordinator", url, "--token-file", str(root / "b.token"),
                                 "--store", str(store), "--interval", ".5"]
                remote_command = "echo $$ > " + shlex.quote(str(root / "agent-b.pid")) + "; exec " + shlex.join(command_agent)
                agents[node] = spawn(["ssh", "-oBatchMode=yes", args.remote_node, remote_command], "agent-b")
            else:
                cli(store, "migration-import", str(root / "transfer.bundle"))
                agents[node] = spawn([sys.executable, str(PROJECT / "node_agent.py"), "--node", node,
                                      "--coordinator", url, "--token-file", str(root / (node + ".token")),
                                      "--store", str(store), "--interval", ".5"], "agent-" + node)
        wait_for(lambda: client.request("GET", "/v1/nodes")["nodes"],
                 lambda rows: all(row["online"] for row in rows))
        def submit(run, node):
            request = {"snapshot": "base", "identity": identity, "run": run, "node": node}
            first = client.request("POST", "/v1/jobs", {"request": request, "key": run})
            repeated = client.request("POST", "/v1/jobs", {"request": request, "key": run})
            assert first["id"] == repeated["id"]
            return first["id"]

        def job_state(job):
            return next(row for row in client.request("GET", "/v1/jobs")["jobs"] if row["id"] == job)

        def runtime(node, run):
            return json.loads(read_node(node, root / node / "runs" / (run + ".json")))

        def state(node, run):
            record = runtime(node, run)
            return json.loads(read_node(node, Path(record["workspace_path"]) / "state.json"))

        a, b = submit("run-a", "a"), submit("run-b", "b")
        for job, node, run in ((a, "a", "run-a"), (b, "b", "run-b")):
            wait_for(lambda: job_state(job), lambda item: item["state"] == "running")
            assert state(node, run)["token"] == before["token"]
        client.request("POST", f"/v1/jobs/{a}/cancel", {})
        wait_for(lambda: job_state(a), lambda item: item["state"] == "cancelled")
        previous = state("b", "run-b")["counter"]
        wait_for(lambda: state("b", "run-b"), lambda item: item["counter"] > previous)
        c = submit("run-c", "a")
        wait_for(lambda: job_state(c), lambda item: item["state"] == "running")
        agents["a"].kill()
        agents["a"].wait(timeout=5)
        wait_for(lambda: not alive(runtime("a", "run-c")), timeout=10)
        wait_for(lambda: job_state(c), lambda item: item["state"] == "unknown", timeout=10)
        assert job_state(c)["node"] == "a"
        agents["a"] = spawn([sys.executable, str(PROJECT / "node_agent.py"), "--node", "a",
                              "--coordinator", url, "--token-file", str(root / "a.token"),
                              "--store", str(root / "a"), "--interval", ".5"], "agent-a")
        wait_for(lambda: job_state(c), lambda item: item["state"] == "failed")
        cluster_id = client.request("GET", "/v1/nodes")["cluster"]
        coordinator.kill()
        coordinator.wait(timeout=5)
        if args.remote_node:
            def remote_stopped():
                record = runtime("b", "run-b")
                code = """import json,sys
sys.path.insert(0,sys.argv[1])
import branch_runtime
record=json.loads(sys.argv[2])
try:
    alive=branch_runtime.identity(record['workload_pid'])==record['identity']
except (FileNotFoundError,ProcessLookupError):
    alive=False
print(json.dumps(not alive))
"""
                return json.loads(remote_python(code, args.remote_project, json.dumps(record)))
            wait_for(remote_stopped, timeout=12)
        else:
            wait_for(lambda: not alive(runtime("b", "run-b")), timeout=10)
        coordinator = spawn(command, "coordinator")
        wait_for(lambda: job_state(b), lambda item: item["state"] == "failed")
        assert client.request("GET", "/v1/nodes")["cluster"] == cluster_id
        assert len(client.request("GET", "/v1/jobs")["jobs"]) == 3
        print("PASS native scheduling, independent cancellation, agent-loss fencing, restart and coordinator-outage fencing",
              "across two SSH-connected hosts" if args.remote_node else "on two local agents")
    finally:
        if args.remote_node:
            code = """import os,signal,sys
from pathlib import Path
file=Path(sys.argv[1])
if file.exists():
    pid=int(file.read_text())
    proc=Path('/proc')/str(pid)/'cmdline'
    if proc.exists() and b'node_agent.py' in proc.read_bytes() and os.fsencode(sys.argv[2]) in proc.read_bytes():
        os.kill(pid,signal.SIGTERM)
"""
            try:
                remote_python(code, root / "agent-b.pid", root / "b")
            except (OSError, subprocess.SubprocessError):
                pass
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
        if source is not None:
            if source.poll() is None:
                source.kill()
            source.wait(timeout=5)
        for log in logs:
            log.close()


def alive(record):
    try:
        return branch_runtime.identity(record["workload_pid"]) == record["identity"]
    except (FileNotFoundError, ProcessLookupError):
        return False


if __name__ == "__main__":
    main()
