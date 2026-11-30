"""Local side of the isolated-workload checkpoint barrier."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import branch_runtime
from coordination import name
from store_lock import locked


def proof(command):
    return {field: name(command[field]) for field in ("checkpoint", "job", "fence")}


def journal_path(directory, command):
    return directory / (name(command["checkpoint"]) + "-" + name(command["job"]) + ".json")


def runtime(engine, task, expected=None):
    record = json.loads((engine.ROOT / "runs" / (name(task["run"]) + ".json")).read_text())
    if record.get("lease_file") != task["lease_file"] or record.get("isolation_mode") != "independent":
        raise ValueError("checkpoint participant has different runtime ownership")
    if expected is not None and record.get("identity") != expected:
        raise ValueError("checkpoint participant generation changed")
    if not engine.branch_alive(record):
        raise ValueError("checkpoint participant is no longer alive")
    branch_runtime.check_lease(task["lease_file"])
    return record


def state(pid):
    return Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[0]


def send(record, signum):
    pid = record["workload_pid"]
    descriptor = os.pidfd_open(pid)
    try:
        if branch_runtime.identity(pid) != record["identity"]:
            raise ValueError("checkpoint participant PID was recycled")
        signal.pidfd_send_signal(descriptor, signum)
    finally:
        os.close(descriptor)


def validate_frozen(record):
    pid = record["workload_pid"]
    proc = Path(f"/proc/{pid}")
    if branch_runtime.identity(pid) != record["identity"] or state(pid) not in (b"T", b"t"):
        raise ValueError("checkpoint participant is not frozen at its recorded generation")
    if len(list((proc / "task").iterdir())) != 1 or (proc / f"task/{pid}/children").read_text().strip():
        raise ValueError("group checkpoints require a single process and thread per participant")
    for kind in ("pid", "mnt", "net", "ipc"):
        if (proc / "ns" / kind).samefile(Path("/proc/self/ns") / kind):
            raise ValueError("group checkpoint participant must have private namespaces")
    status = (proc / "status").read_text().splitlines()
    inner = [line.split()[-1] for line in status if line.startswith("NSpid:")]
    visible = {entry.name for entry in (proc / "root/proc").iterdir() if entry.name.isdecimal()}
    if len(inner) != 1 or visible != {"1", inner[0]}:
        raise ValueError("unexpected processes in checkpoint participant namespace")
    # Reject communication channels instead of claiming an unrecorded channel state.
    for descriptor in (proc / "fd").iterdir():
        if not descriptor.samefile("/dev/null"):
            raise ValueError("group checkpoints reject open files, sockets, pipes and external IPC")
    for line in (proc / "maps").read_bytes().splitlines():
        parts = line.split(None, 5)
        if parts[1].endswith(b"s") and (b"w" in parts[1] or len(parts) < 6 or not parts[5].startswith(b"/")):
            raise ValueError("group checkpoints reject writable or anonymous shared mappings")
    target = Path(record["workspace_target"])
    data = Path(record["workspace_path"])
    if data.resolve(strict=True) != data or not (proc / "root" / target.relative_to("/")).samefile(data):
        raise ValueError("checkpoint private workspace mount changed")


def freeze(engine, task, command, path):
    if path.exists():
        journal = json.loads(path.read_text())
        if journal["proof"] != proof(command):
            raise ValueError("conflicting checkpoint journal")
        if journal["state"] in ("frozen", "prepared"):
            validate_frozen(runtime(engine, task, journal["identity"]))
            return
        if journal["state"] == "released":
            raise ValueError("checkpoint barrier already released")
    else:
        record = runtime(engine, task)
        if state(record["workload_pid"]) in (b"T", b"t"):
            raise ValueError("participant was paused before this checkpoint barrier")
        journal = {"proof": proof(command), "run": task["run"], "lease_file": task["lease_file"],
                   "snapshot": command["snapshot"], "identity": record["identity"],
                   "workload_pid": record["workload_pid"], "state": "freezing"}
        engine.write_runtime(path, journal, exclusive=True)
    record = runtime(engine, task, journal["identity"])
    send(record, signal.SIGSTOP)
    deadline = time.monotonic() + 2
    while state(record["workload_pid"]) not in (b"T", b"t") and time.monotonic() < deadline:
        time.sleep(.01)
    validate_frozen(record)
    engine.write_runtime(path, {**journal, "state": "frozen"})


def artifact(engine, journal):
    ref = engine.read_ref(journal["snapshot"])
    expected = {**journal["proof"], "identity": journal["identity"]}
    if ref.get("distributed_checkpoint") != expected:
        raise ValueError("checkpoint artifact has a different barrier proof")
    images = engine.ROOT / "objects" / ref["object"]
    if (engine.digest(images) != ref["object"]
            or json.loads((images / "execsnap-group.json").read_text()) != expected):
        raise ValueError("checkpoint artifact integrity or barrier proof failed")
    engine.files_object(ref)
    from coordination import snapshot_identity
    result = {"snapshot": journal["snapshot"], "object": ref["object"], "files_object": ref["files_object"]}
    # Older Phase 8 captures remain usable as checkpoints; Phase 9 requires a
    # newly captured compatibility identity rather than inventing one for them.
    if ref.get('migration_profile') and (not journal.get('artifact') or 'identity' in journal['artifact']):
        result['identity'] = snapshot_identity(ref)
    return result


def capture(engine, path):
    path = Path(path).resolve(strict=True)
    journal = json.loads(path.read_text())
    if journal["state"] not in ("frozen", "capturing", "prepared"):
        raise ValueError("checkpoint participant capture is no longer active")
    task = {"run": journal["run"], "lease_file": journal["lease_file"]}
    record = runtime(engine, task, journal["identity"])
    validate_frozen(record)
    if engine.snapshot_path(journal["snapshot"]).exists():
        result = artifact(engine, journal)
    else:
        if journal["state"] not in ("frozen", "capturing"):
            raise ValueError("participant did not reach the freeze barrier")
        engine.write_runtime(path, {**journal, "state": "capturing"})
        marker = {**journal["proof"], "identity": journal["identity"]}
        engine.checkpoint_branch(argparse.Namespace(run=task["run"], name=journal["snapshot"],
                                                   incremental=False, keep_stopped=True, checkpoint_proof=marker))
        validate_frozen(runtime(engine, task, journal["identity"]))
        result = artifact(engine, journal)
    pins = engine.ROOT / "checkpoint_pins"
    pins.mkdir(exist_ok=True)
    pin = pins / journal["snapshot"]
    if pin.exists():
        if json.loads(pin.read_text()) != journal["proof"]:
            raise ValueError("conflicting checkpoint retention pin")
    else:
        engine.write_runtime(pin, journal["proof"], exclusive=True)
    engine.write_runtime(path, {**journal, "state": "prepared", "artifact": result})


def release(engine, task, path, resume):
    if not path.exists():
        return True  # Journaling precedes SIGSTOP, so this member never froze locally.
    journal = json.loads(path.read_text())
    if journal["state"] == "released":
        return True
    if journal.get("run") is None:
        engine.write_runtime(path, {**journal, "state": "released"})
        return True
    record_path = engine.ROOT / "runs" / (name(journal["run"]) + ".json")
    missing_runtime = not record_path.exists()
    record = (json.loads(record_path.read_text()) if not missing_runtime else
              {"workload_pid": journal["workload_pid"], "identity": journal["identity"]})
    if record is not None and record.get("identity") != journal["identity"]:
        raise ValueError("checkpoint participant generation changed before release")
    if record and engine.branch_alive(record):
        owned = not missing_runtime and task is not None and task.get("lease_file") == journal["lease_file"]
        try:
            branch_runtime.check_lease(journal["lease_file"])
        except (OSError, ValueError, RuntimeError):
            owned = False
        if (journal["state"] == "capturing" or journal.get("capture_incomplete")) and not engine.snapshot_path(journal["snapshot"]).exists():
            # A killed dump launcher may leave CRIU running. Tear down the namespace.
            owned = False
        if not resume or not owned:
            # A later heartbeat must not undo this local fencing decision.
            send(record, signal.SIGKILL)
            return False
        if state(record["workload_pid"]) in (b"T", b"t"):
            send(record, signal.SIGCONT)
    engine.write_runtime(path, {**journal, "state": "released"})
    return True


def handle(engine, task, command, directory, stopping=False):
    directory.mkdir(parents=True, exist_ok=True)
    path = journal_path(directory, command)
    with locked(engine.ROOT):
        if command["action"] == "release":
            if path.exists() and json.loads(path.read_text())["proof"] != proof(command):
                raise ValueError("checkpoint release has a different barrier generation")
            if task is not None and (task["fence"], task["session"]) != (command["fence"], command["session"]):
                task = None
            released = release(engine, task, path, resume=not stopping and task is not None and not task.get("acked"))
            if released and command["set_state"] == "aborted":
                pin = engine.ROOT / "checkpoint_pins" / command["snapshot"]
                if pin.exists():
                    if json.loads(pin.read_text()) != proof(command):
                        raise ValueError("conflicting checkpoint retention pin")
                    pin.unlink()
                    engine.sync_directory(pin.parent)
            return
        if task is None or task["fence"] != command["fence"] or task["session"] != command["session"]:
            raise ValueError("checkpoint participant assignment is stale")
        if command["action"] == "freeze":
            freeze(engine, task, command, path)
            return
        if not path.exists():
            raise ValueError("checkpoint freeze acknowledgement is missing locally")
    if command["action"] == "capture":
        env = dict(os.environ, EXECSNAP_STORE=str(engine.ROOT))
        try:
            with path.with_suffix(".log").open("ab") as log:
                subprocess.run([sys.executable, str(Path(engine.__file__).resolve()), "group-capture", str(path)],
                               env=env, check=True, timeout=max(5, min(3600, command["remaining_seconds"] + 5)),
                               stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        except subprocess.TimeoutExpired:
            journal = json.loads(path.read_text())
            record = json.loads((engine.ROOT / "runs" / (name(journal["run"]) + ".json")).read_text())
            if record.get("identity") != journal["identity"]:
                raise ValueError("checkpoint timeout participant generation changed")
            if engine.branch_alive(record):
                send(record, signal.SIGKILL)
            raise


def report(engine, command, directory):
    path = journal_path(directory, command)
    if not path.exists():
        if command["action"] == "release":
            return {**proof(command), "state": "released"}
        return None
    journal = json.loads(path.read_text())
    if (journal["state"] == "released" and command.get("set_state") == "aborted"
            and (engine.ROOT / "checkpoint_pins" / command["snapshot"]).exists()):
        return None
    if journal["state"] not in ("frozen", "prepared", "released", "failed"):
        return None
    if journal["state"] in ("frozen", "prepared") and command["action"] != "release":
        try:
            task = {"run": journal["run"], "lease_file": journal["lease_file"]}
            record = runtime(engine, task, journal["identity"])
            if state(record["workload_pid"]) not in (b"T", b"t"):
                raise ValueError("checkpoint participant resumed before global decision")
        except (OSError, ValueError, RuntimeError) as exc:
            return {**proof(command), "state": "failed", "error": str(exc)[:1024]}
    value = {**proof(command), "state": journal["state"]}
    if journal.get("artifact") is not None:
        value["artifact"] = journal["artifact"]
    if journal.get("error"):
        value["error"] = journal["error"]
    return value


def failed(engine, command, directory, error):
    directory.mkdir(parents=True, exist_ok=True)
    path = journal_path(directory, command)
    if path.exists():
        journal = json.loads(path.read_text())
        capture_incomplete = journal["state"] == "capturing" or journal.get("capture_incomplete", False)
    else:
        # Freeze writes the journal before signalling the workload.
        journal = {"proof": proof(command), "snapshot": command["snapshot"], "run": None}
        capture_incomplete = False
    engine.write_runtime(path, {**journal, "state": "failed", "capture_incomplete": capture_incomplete,
                                "error": str(error)[:1024]})
