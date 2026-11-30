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
    parser.add_argument("--checkpoint-test", action="store_true")
    parser.add_argument('--recovery-test', action='store_true')
    parser.add_argument("--remote-node")
    parser.add_argument("--remote-project")
    parser.add_argument('--etcd-endpoint', help='use a disposable key in this test etcd authority')
    args = parser.parse_args()
    args.checkpoint_test = args.checkpoint_test or args.recovery_test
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
    client = Client(url, (root / "admin.token").read_text().strip(), timeout=5 if args.etcd_endpoint else 1)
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

    lease_seconds = 10 if args.checkpoint_test else 6
    command = [sys.executable, str(PROJECT / "coordinator_api.py"), "--database", str(root / "cluster.db"),
               "--token-file", str(root / "admin.token"), "--port", str(port), "--lease-seconds", str(lease_seconds)]
    if args.etcd_endpoint:
        command[2:4] = ['--etcd-endpoint', args.etcd_endpoint,
                        '--etcd-state-key', '/execsnap/tests/' + root.name]
        subprocess.run(command + ['--bootstrap-etcd'], check=True, timeout=30)
    coordinator = spawn(command, "coordinator")
    source = None
    try:
        wait_for(lambda: client.request("GET", "/v1/nodes"))
        for node in ("a", "b"):
            client.request("POST", "/v1/nodes", {"node": node, "token": (root / (node + ".token")).read_text().strip(),
                                                "capacity": 2 if args.recovery_test else 1, "labels": {"zone": node}})
        data = root / "data"
        data.mkdir()
        worker = """import json,os,secrets,sys,time
from pathlib import Path
token=secrets.token_hex(16); root=Path(sys.argv[1]); channels=None
for counter in range(1800):
    if (root/'unsupported').exists() and channels is None:
        channels=os.pipe()
    if not (root/'unsupported').exists() and channels is not None:
        os.close(channels[0]); os.close(channels[1]); channels=None
    held=(root/'hold').exists()
    pending=root/'state.tmp'
    pending.write_text(json.dumps({'token':token,'counter':counter,'external':channels is not None,'held':held}))
    pending.replace(root/'state.json')
    time.sleep(1 if held else .1)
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
        if args.checkpoint_test:
            def control(node, run, filename, present):
                path = Path(runtime(node, run)["workspace_path"]) / filename
                if node == "b" and args.remote_node:
                    remote_python("from pathlib import Path; import sys; p=Path(sys.argv[1]); "
                                  "p.write_text('1') if sys.argv[2]=='1' else p.unlink(missing_ok=True)",
                                  path, "1" if present else "0")
                elif present:
                    path.write_text("1")
                else:
                    path.unlink(missing_ok=True)

            for node, run in (("a", "run-a"), ("b", "run-b")):
                control(node, run, "hold", True)
                wait_for(lambda n=node, r=run: state(n, r), lambda item: item["held"])
            request = {"name": "consistent", "jobs": [a, b], "key": "consistent", "timeout": 60}
            group = client.request("POST", "/v1/checkpoints", request)
            assert client.request("POST", "/v1/checkpoints", request)["id"] == group["id"]
            checkpoint = wait_for(lambda: client.request("GET", "/v1/checkpoints/" + group["id"]),
                                  lambda item: item["state"] == "committed" and item["released"], timeout=65)
            assert len(checkpoint["manifest"]["participants"]) == 2
            for member in checkpoint["manifest"]["participants"]:
                node = member["node"]
                reference = json.loads(read_node(node, root / node / "refs" / member["snapshot"]))
                assert reference["object"] == member["object"]
                assert reference["files_object"] == member["files_object"]
                saved = json.loads(read_node(node, root / node / "files" / member["files_object"] / "state.json"))
                assert saved["token"] == before["token"] and saved["held"]
                pin = json.loads(read_node(node, root / node / "checkpoint_pins" / member["snapshot"]))
                assert pin["checkpoint"] == group["id"]
            for node, run in (("a", "run-a"), ("b", "run-b")):
                control(node, run, "hold", False)
                value = state(node, run)["counter"]
                wait_for(lambda n=node, r=run: state(n, r), lambda item: item["counter"] > value)

            if args.recovery_test:
                snapshots = {m['node']: m['snapshot'] for m in checkpoint['manifest']['participants']}
                wait_for(lambda: client.request('GET', '/v1/nodes')['nodes'],
                         lambda rows: all(snapshots[n['id']] in n['catalog'] for n in rows), timeout=45)

                def signal_agent_b(signum):
                    if args.remote_node:
                        remote_python("import os,sys; from pathlib import Path; pid=int(Path(sys.argv[1]).read_text()); "
                                      "assert b'node_agent.py' in Path('/proc/'+str(pid)+'/cmdline').read_bytes(); "
                                      "os.kill(pid,int(sys.argv[2]))", root / 'agent-b.pid', int(signum))
                    else:
                        agents['b'].send_signal(signum)

                def recovery_request(label, mode='branch'):
                    body = dict(checkpoint=group['id'], name=label, key=label, mode=mode, timeout=90)
                    item = client.request('POST', '/v1/recoveries', body)
                    assert client.request('POST', '/v1/recoveries', body)['id'] == item['id']
                    return item

                def recovery_status(item):
                    return client.request('GET', '/v1/recoveries/' + item['id'])

                signal_agent_b(signal.SIGSTOP)
                try:
                    branched = recovery_request('branch-restart')
                    pending = wait_for(lambda: recovery_status(branched),
                                       lambda item: any(m['node']=='a' and m['state']=='prepared' for m in item['members']),
                                       timeout=6)
                    assert pending['decision'] is None
                    member_a = next(m for m in pending['members'] if m['node']=='a')
                    record = runtime('a', member_a['run'])
                    assert Path('/proc/'+str(record['workload_pid'])+'/stat').read_bytes().rsplit(b')',1)[1].split()[0] == b'T'
                    assert not Path(record['release_file']).exists()
                    saved_a = next(m for m in checkpoint['manifest']['participants'] if m['node']=='a')
                    captured = json.loads(read_node('a', root / 'a/files' / saved_a['files_object'] / 'state.json'))
                    assert state('a', member_a['run']) == captured
                    coordinator.kill()
                    coordinator.wait(timeout=5)
                    coordinator = spawn(command, 'coordinator')
                    wait_for(lambda: client.request('GET', '/v1/nodes'), timeout=3)
                finally:
                    signal_agent_b(signal.SIGCONT)
                branched = wait_for(lambda: recovery_status(branched), lambda item: item['state']=='running', timeout=45)
                assert branched['decision']=='commit' and branched['manifest_hash']==checkpoint['manifest_hash']
                for member in branched['members']:
                    node, run = member['node'], member['run']
                    assert state(node, run)['token']==before['token']
                    assert state(node, run)['counter'] < state(node, 'run-'+node)['counter']
                    assert runtime(node, run)['workspace_path'] != runtime(node, 'run-'+node)['workspace_path']
                    assert runtime(node, run)['identity']['pid_ns'] != runtime(node, 'run-'+node)['identity']['pid_ns']
                    control(node, run, 'hold', False)
                    value = state(node, run)['counter']
                    wait_for(lambda n=node,r=run: state(n,r), lambda value2: value2['counter']>value)
                    assert job_state(a if node=='a' else b)['state']=='running'
                client.request('POST', '/v1/recoveries/'+branched['id']+'/abort', {})
                wait_for(lambda: recovery_status(branched), lambda item: item['state']=='failed', timeout=20)

                # A prepared peer must never run when another node cannot restore.
                # Only the disposable test-store reference is temporarily moved.
                missing = root / 'b/refs' / snapshots['b']
                hidden = missing.with_suffix('.held')
                signal_agent_b(signal.SIGSTOP)
                try:
                    failed = recovery_request('partial-restore-failure')
                    wait_for(lambda: recovery_status(failed),
                             lambda item: any(m['node']=='a' and m['state']=='prepared' for m in item['members']), timeout=6)
                    if args.remote_node:
                        remote_python('from pathlib import Path; import sys; Path(sys.argv[1]).rename(sys.argv[2])', missing, hidden)
                    else:
                        missing.rename(hidden)
                finally:
                    signal_agent_b(signal.SIGCONT)
                try:
                    failed = wait_for(lambda: recovery_status(failed), lambda item: item['state']=='aborted', timeout=30)
                    assert failed['decision']=='abort'
                    for member in failed['members']:
                        if member['node']=='a':
                            record=runtime('a',member['run'])
                            assert not Path(record['release_file']).exists() and not alive(record)
                finally:
                    if args.remote_node:
                        remote_python('from pathlib import Path; import sys; Path(sys.argv[1]).rename(sys.argv[2])', hidden, missing)
                    elif hidden.exists():
                        hidden.rename(missing)
                rolled = recovery_request('rollback-originals', 'rollback')
                rolled = wait_for(lambda: recovery_status(rolled), lambda item: item['state']=='running', timeout=60)
                assert all(job_state(job)['state']=='cancelled' for job in (a,b))
                for member in rolled['members']:
                    assert state(member['node'], member['run'])['token']==before['token']
                client.request('POST', '/v1/recoveries/'+rolled['id']+'/abort', {})
                wait_for(lambda: recovery_status(rolled), lambda item: item['state']=='failed', timeout=20)
                print('PASS native group branching, paused preparation, coordinator restart, partial-restore abort and fenced rollback',
                      'across two SSH-connected hosts' if args.remote_node else 'on two local agents', flush=True)
                return

            # An open pipe is outside the consistency profile. Abort releases the good participant.
            control("b", "run-b", "unsupported", True)
            wait_for(lambda: state("b", "run-b"), lambda item: item["external"])
            rejected = client.request("POST", "/v1/checkpoints",
                                      {"name": "rejected", "jobs": [a, b], "key": "rejected", "timeout": 30})
            outcome = wait_for(lambda: client.request("GET", "/v1/checkpoints/" + rejected["id"]),
                               lambda item: item["state"] == "aborted" and item["released"], timeout=35)
            assert outcome["manifest"] is None
            control("b", "run-b", "unsupported", False)
            for node, run in (("a", "run-a"), ("b", "run-b")):
                value = state(node, run)["counter"]
                wait_for(lambda n=node, r=run: state(n, r), lambda item: item["counter"] > value)
            print("PASS consistent group commit, immutable artifacts, retention pins and unsupported-IPC abort recovery",
                  flush=True)
        client.request("POST", f"/v1/jobs/{a}/cancel", {})
        wait_for(lambda: job_state(a), lambda item: item["state"] == "cancelled")
        previous = state("b", "run-b")["counter"]
        wait_for(lambda: state("b", "run-b"), lambda item: item["counter"] > previous)
        c = submit("run-c", "a")
        wait_for(lambda: job_state(c), lambda item: item["state"] == "running")
        agents["a"].kill()
        agents["a"].wait(timeout=5)
        wait_for(lambda: not alive(runtime("a", "run-c")), timeout=lease_seconds + 5)
        wait_for(lambda: job_state(c), lambda item: item["state"] == "unknown", timeout=lease_seconds + 5)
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
            wait_for(remote_stopped, timeout=lease_seconds + 5)
        else:
            wait_for(lambda: not alive(runtime("b", "run-b")), timeout=lease_seconds + 5)
        coordinator = spawn(command, "coordinator")
        wait_for(lambda: job_state(b), lambda item: item["state"] == "failed")
        assert client.request("GET", "/v1/nodes")["cluster"] == cluster_id
        assert len(client.request("GET", "/v1/jobs")["jobs"]) == 3
        if args.checkpoint_test:
            d, e = submit("run-d", "a"), submit("run-e", "b")
            for job in (d, e):
                wait_for(lambda j=job: job_state(j), lambda item: item["state"] == "running")

            def signal_b(signum):
                if args.remote_node:
                    remote_python(
                        "import os,signal,sys; from pathlib import Path; pid=int(Path(sys.argv[1]).read_text()); "
                        "assert b'node_agent.py' in Path('/proc/'+str(pid)+'/cmdline').read_bytes(); "
                        "os.kill(pid,int(sys.argv[2]))", root / "agent-b.pid", int(signum))
                else:
                    agents["b"].send_signal(signum)

            signal_b(signal.SIGSTOP)
            try:
                restart_group = client.request("POST", "/v1/checkpoints",
                    {"name": "restart-barrier", "jobs": [d, e], "key": "restart-barrier", "timeout": 60})
                wait_for(lambda: client.request("GET", "/v1/checkpoints/" + restart_group["id"]),
                         lambda item: any(m["node"] == "a" and m["state"] == "frozen" for m in item["members"]),
                         timeout=4)
                coordinator.kill()
                coordinator.wait(timeout=5)
                coordinator = spawn(command, "coordinator")
            finally:
                signal_b(signal.SIGCONT)
            recovered = wait_for(lambda: client.request("GET", "/v1/checkpoints/" + restart_group["id"]),
                                 lambda item: item["state"] == "committed" and item["released"], timeout=65)
            assert recovered["manifest"]["checkpoint"] == restart_group["id"]
            for job in (d, e):
                client.request("POST", f"/v1/jobs/{job}/cancel", {})
                wait_for(lambda j=job: job_state(j), lambda item: item["state"] == "cancelled")
            print("PASS coordinator restart during a partially frozen barrier", flush=True)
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
