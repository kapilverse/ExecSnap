"""Linux node agent for coordinator-owned migration restores."""
import argparse
import contextlib
import io
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import uuid

import branch_runtime
from coordination import TERMINAL, name, snapshot_identity
from coordinator_api import Client, APIError
import execsnap
from execsnap_service import load_token
import migration_cli
import distributed_runtime


class Agent:
    def __init__(self, node, client, store):
        self.node, self.client, self.store = name(node), client, Path(store).resolve()
        self.directory = self.store / ("agent-" + self.node)
        self.tasks_dir = self.directory / "tasks"
        self.tasks_dir.mkdir(parents=True, exist_ok=True)
        self.boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        path = self.directory / "session.json"
        previous = json.loads(path.read_text()) if path.exists() else {}
        self.session = previous.get("session") if previous.get("boot") == self.boot else uuid.uuid4().hex
        self.cluster = previous.get("cluster")
        self.save_session()
        self.tasks = {path.stem: json.loads(path.read_text()) for path in self.tasks_dir.glob("*.json")}
        self.processes = {}
        self.catalog = {}
        self.catalog_at = 0
        self.catalog_thread = None
        self.stopping = False
        self.checkpoint_commands = {}
        self.checkpoint_workers = {}

    def save_session(self):
        execsnap.write_runtime(self.directory / "session.json",
                              {"boot": self.boot, "session": self.session, "cluster": self.cluster})

    def save(self, task):
        execsnap.write_runtime(self.tasks_dir / (task["id"] + ".json"), task)
        self.tasks[task["id"]] = task

    def renew(self, task, deadline):
        execsnap.write_runtime(Path(task["lease_file"]), {"boot": self.boot, "deadline": deadline})

    def refresh_catalog(self):
        if self.catalog_thread is not None and self.catalog_thread.is_alive():
            return
        if self.catalog_at and time.monotonic() - self.catalog_at < 30:
            return
        self.catalog_thread = threading.Thread(target=self.scan_catalog, daemon=True)
        self.catalog_thread.start()

    def scan_catalog(self):
        # Immutable object reads can be slow. Keep lease heartbeats on the main loop.
        catalog = {}
        try:
            for ref in sorted((self.store / "refs").glob("*")):
                if len(catalog) >= 128:
                    break
                try:
                    metadata = execsnap.read_ref(ref.name)
                    identity = snapshot_identity(metadata)
                    if self.catalog.get(ref.name) != identity:
                        with contextlib.redirect_stdout(io.StringIO()):
                            migration_cli.check(argparse.Namespace(name=ref.name), execsnap)
                    catalog[ref.name] = identity
                except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
                    continue
            self.catalog = catalog
        finally:
            self.catalog_at = time.monotonic()

    def observe(self, task):
        if task.get("acked") or task["session"] != self.session:
            return None
        # Older agents used 'cancelled' for every pre-launch refusal. The
        # coordinator decides whether a stop was requested for this assignment.
        if task.get("phase") in ("not_started", "cancelled"):
            return {"id": task["id"], "fence": task["fence"], "state": "failed",
                    "error": task.get("error", "execution did not start")}
        path = self.store / "runs" / (task["run"] + ".json")
        record = json.loads(path.read_text()) if path.exists() else None
        if record and record.get("identity"):
            if record.get("lease_file") != task["lease_file"]:
                return {"id": task["id"], "fence": task["fence"], "state": "unknown",
                        "error": "local execution ownership metadata differs"}
            if execsnap.branch_alive(record):
                if record.get('release_file') and record.get('state') == 'starting':
                    return None  # The launcher has not persisted the supervisor's paused acknowledgement.
                if record.get('state') == 'prepared':
                    if distributed_runtime.state(record['workload_pid']) in (b'T', b't'):
                        return {'id': task['id'], 'fence': task['fence'], 'state': 'prepared'}
                    execsnap.write_runtime(path, {**record, 'state': 'running'})
                return {"id": task["id"], "fence": task["fence"], "state": "running"}
        child = self.processes.get(task["id"])
        launching = child is not None and child.poll() is None
        if child is None and task.get("launcher_identity"):
            try:
                launching = branch_runtime.identity(task["launcher_pid"]) == task["launcher_identity"]
            except (FileNotFoundError, ProcessLookupError):
                launching = False
        if launching:
            return None
        if record and record.get("state") in ("prepared", "running", "failed"):
            if record["state"] == "failed":
                state, error = "failed", str(record.get("error", ""))[:512]
            else:
                outcome = Path(record["outcome_file"]) if record.get("outcome_file") else None
                if outcome is None or not outcome.is_file():
                    return {"id": task["id"], "fence": task["fence"], "state": "unknown",
                            "error": "execution ended without a durable supervisor outcome"}
                result = json.loads(outcome.read_text())
                state = "completed" if result.get("exit_code") == 0 else "failed"
                error = "" if state == "completed" else json.dumps(result)[:512]
            return {"id": task["id"], "fence": task["fence"], "state": state, "error": error}
        if record is None and child is not None and child.poll() is not None:
            # A live agent observed its own launcher exit before start_execution
            # published a runtime reservation. No namespace could have launched:
            # the reservation always precedes spawning the namespace supervisor.
            task = {**task, 'phase': 'failed', 'error': f'launcher exited before runtime creation ({child.returncode})'}
            self.save(task)
        if record is None and task.get('phase') == 'failed':
            return {'id': task['id'], 'fence': task['fence'], 'state': 'failed', 'error': task['error']}
        # An interrupted launch with no durable runtime identity stays unresolved.
        return {"id": task["id"], "fence": task["fence"], "state": "unknown",
                "error": "launch outcome needs inspection"}

    def launch(self, job, deadline):
        task = {"id": job["id"], "fence": job["fence"], "session": self.session,
                "run": job["request"]["run"],
                "lease_file": str(self.tasks_dir / (job["id"] + ".lease"))}
        if job['request'].get('recovery'):
            task['release_file'] = str(self.tasks_dir / (job['id'] + '-' + job['fence'] + '.release'))
        if job["stop_requested"]:
            task["error"] = "execution cancelled before launch"
        elif self.stopping:
            task["error"] = "node agent stopping before launch"
        elif self.catalog.get(job["request"]["snapshot"]) != job["request"]["identity"]:
            task["error"] = "assigned checkpoint missing or changed before launch"
        if "error" in task:
            task["phase"] = "not_started"
            self.renew(task, 0)
            self.save(task)
            return
        self.renew(task, deadline)
        task["phase"] = "launching"
        self.save(task)
        env = dict(os.environ, EXECSNAP_STORE=str(self.store))
        with (self.tasks_dir / (job["id"] + ".log")).open("ab") as log:
            process = subprocess.Popen(
                [sys.executable, str(Path(execsnap.__file__).resolve()), "migration-restore",
                 job["request"]["snapshot"], task["run"], "--lease-file", task["lease_file"],
                 "--expected-identity", job["request"]["identity"],
                 *(['--release-file', task['release_file'], '--release-token', task['fence']]
                   if task.get('release_file') else [])],
                env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        self.processes[task["id"]] = process
        task["launcher_pid"] = process.pid
        try:
            task["launcher_identity"] = branch_runtime.identity(process.pid)
        except (FileNotFoundError, ProcessLookupError):
            pass
        self.save(task)

    def retire_stale_reports(self):
        remote = self.client.request("GET", f"/v1/nodes/{self.node}/jobs")["jobs"]
        owners = {job["id"]: job for job in remote}
        for task in self.tasks.values():
            job = owners.get(task["id"])
            if (job is None or job["fence"] != task["fence"] or job["session"] != task["session"]
                    or job["state"] in TERMINAL):
                self.renew(task, 0)
                self.save({**task, "acked": True})

    def checkpoint_reports(self):
        directory = self.directory / "checkpoints" if getattr(self, "checkpoint_commands", {}) else None
        reports = []
        for command in getattr(self, "checkpoint_commands", {}).values():
            worker = getattr(self, "checkpoint_workers", {}).get((command["checkpoint"], command["job"]))
            if command["action"] == "release" and worker is not None and worker.is_alive():
                continue
            value = distributed_runtime.report(execsnap, command, directory)
            if value is not None:
                reports.append(value)
        return reports

    def checkpoint_actions(self, commands):
        if not commands and not getattr(self, "checkpoint_commands", {}):
            return
        directory = self.directory / "checkpoints"
        self.checkpoint_commands = {(value["checkpoint"], value["job"]): value for value in commands}
        for key, command in self.checkpoint_commands.items():
            worker = self.checkpoint_workers.get(key)
            if worker is not None and worker.is_alive():
                continue
            path = distributed_runtime.journal_path(directory, command)
            journal = json.loads(path.read_text()) if path.exists() else {}
            phase = journal.get("state")
            if ((command["action"] == "freeze" and phase in ("frozen", "prepared", "failed"))
                    or (command["action"] == "capture" and phase in ("prepared", "failed"))
                    or (command["action"] == "release" and phase == "released"
                        and (command["set_state"] == "committed" or not
                             (self.store / "checkpoint_pins" / command["snapshot"]).exists()))):
                continue
            task = self.tasks.get(command["job"])

            def run(value=command, owner=task):
                try:
                    if self.stopping and value["action"] != "release":
                        raise RuntimeError("node agent is stopping during checkpoint barrier")
                    distributed_runtime.handle(execsnap, owner, value, directory, stopping=self.stopping)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                    logging.error("checkpoint participant failed: %s", exc)
                    distributed_runtime.failed(execsnap, value, directory, exc)

            worker = threading.Thread(target=run, daemon=True)
            self.checkpoint_workers[key] = worker
            worker.start()

    def tick(self):
        if not self.stopping:
            self.refresh_catalog()
        reports = [report for task in list(self.tasks.values()) if (report := self.observe(task)) is not None]
        sent = time.monotonic()
        response = self.client.request("POST", f"/v1/nodes/{self.node}/heartbeat",
                                       {"session": self.session, "boot": self.boot,
                                        "catalog": {} if self.stopping else self.catalog, "reports": reports,
                                        'capabilities': ['paused-group-restore-v1'],
                                        "checkpoint_reports": self.checkpoint_reports()})
        if self.cluster is not None and self.cluster != response["cluster"]:
            raise RuntimeError("coordinator identity changed; inspect node enrollment")
        if self.cluster is None:
            self.cluster = response["cluster"]
            self.save_session()
        deadline = sent + response["lease_seconds"] - 1
        jobs = {job["id"]: job for job in response["jobs"]}
        for report in reports:
            if report["id"] not in jobs:
                task = self.tasks[report["id"]]
                self.renew(task, 0)
                self.save({**task, "acked": True})
        for job in jobs.values():
            task = self.tasks.get(job["id"])
            if job["session"] != self.session:
                continue
            if task is None:
                if deadline <= time.monotonic():
                    continue
                self.launch(job, deadline)
            elif task["fence"] == job["fence"]:
                self.renew(task, 0 if job["stop_requested"] or self.stopping else deadline)
                if (task.get('release_file') and job['id'] in response.get('release_jobs', [])
                        and not job['stop_requested'] and not self.stopping and deadline > time.monotonic()):
                    gate = Path(task['release_file'])
                    if not gate.exists():
                        execsnap.write_runtime(gate, {'token': task['fence']}, exclusive=True)
        self.checkpoint_actions(response.get("checkpoints", []))

    def stop(self):
        self.stopping = True
        for task in self.tasks.values():
            self.renew(task, 0)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                self.tick()
            except (OSError, ValueError, RuntimeError):
                pass
            if all(task.get("acked") or ((report := self.observe(task)) is not None
                       and report["state"] in ("completed", "failed"))
                   for task in self.tasks.values()):
                break
            time.sleep(.2)


def main():
    parser = argparse.ArgumentParser(description="ExecSnap Linux coordinator node agent")
    parser.add_argument("--node", required=True)
    parser.add_argument("--coordinator", required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--interval", type=float, default=2)
    parser.add_argument('--ca-file', type=Path)
    args = parser.parse_args()
    if sys.platform != "linux" or not hasattr(os, "pidfd_open") or os.geteuid() != 0:
        parser.error("node execution requires root on Linux with pidfd support")
    if not 0.2 <= args.interval <= 2:
        parser.error("heartbeat interval must be between 0.2 and 2 seconds")
    os.umask(0o077)
    execsnap.ROOT = args.store.resolve()
    client = Client(args.coordinator, load_token(args.token_file), timeout=3, ca_file=args.ca_file)
    stop = False

    def shutdown(signum, frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    import fcntl
    directory = execsnap.ROOT / ("agent-" + name(args.node))
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "agent.lock").open("a") as ownership:
        try:
            fcntl.flock(ownership, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "another agent already owns this node state directory\n")
        agent = Agent(args.node, client, execsnap.ROOT)
        try:
            while not stop:
                started = time.monotonic()
                try:
                    agent.tick()
                except APIError as exc:
                    logging.error("coordinator rejected heartbeat: %s", exc)
                    if exc.status == 409:
                        try:
                            agent.retire_stale_reports()
                        except (OSError, RuntimeError):
                            logging.exception("node ownership reconciliation failed")
                except (OSError, ValueError, RuntimeError):
                    logging.exception("node heartbeat failed; execution leases will expire")
                time.sleep(max(0, args.interval - (time.monotonic() - started)))
        finally:
            agent.stop()


if __name__ == "__main__":
    main()
