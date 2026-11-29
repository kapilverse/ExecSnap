"""Offline migration admission and source fencing."""
import json
import os
from pathlib import Path
import signal
from types import SimpleNamespace

import branch_runtime
import migration_bundle
import migration_compat


def capture(args, engine):
    engine.snapshot_path(args.name)
    if engine.snapshot_path(args.name).exists():
        raise FileExistsError("migration checkpoint already exists")
    migration_compat.capture_profile(args.pid)
    identity = branch_runtime.identity(args.pid)
    directory = engine.ROOT / "migrations"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (args.name + ".json")
    record = {"snapshot": args.name, "pid": args.pid, "identity": identity, "state": "capturing"}
    engine.write_runtime(path, record, exclusive=True)
    try:
        if branch_runtime.identity(args.pid) != identity:
            raise ValueError("source process identity changed")
        engine.checkpoint(args)
        if branch_runtime.identity(args.pid) != identity or process_state(args.pid) not in ("T", "t"):
            raise RuntimeError("migration source fence could not be confirmed")
        engine.write_runtime(path, {**record, "state": "stopped"})
    except BaseException as exc:
        engine.write_runtime(path, {**record, "state": "failed", "error": str(exc)})
        raise


def process_state(pid):
    return Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[0].decode()


def source_status(args, engine):
    engine.snapshot_path(args.name)
    path = engine.ROOT / "migrations" / (args.name + ".json")
    record = json.loads(path.read_text())
    try:
        matches = branch_runtime.identity(record["pid"]) == record["identity"]
        state = process_state(record["pid"]) if matches else "replaced"
    except (FileNotFoundError, ProcessLookupError):
        state = "exited"
    print(json.dumps({**record, "process_state": state}, indent=2))


def resume(args, engine):
    engine.snapshot_path(args.name)
    path = engine.ROOT / "migrations" / (args.name + ".json")
    record = json.loads(path.read_text())
    if not args.destination_stopped:
        raise ValueError("confirm destination is stopped before resuming the source")
    pid = record["pid"]
    fd = os.pidfd_open(pid)
    try:
        if branch_runtime.identity(pid) != record["identity"]:
            raise ValueError("source process identity changed")
        signal.pidfd_send_signal(fd, signal.SIGCONT)
    finally:
        os.close(fd)
    engine.write_runtime(path, {**record, "state": "resumed"})
    print(f"resumed source {args.name}")


def check(args, engine):
    ref = engine.read_ref(args.name)
    if ref.get("backend", "criu") != "criu" or not ref.get("files_source") or not ref.get("files_object"):
        raise ValueError("migration requires native images and captured application data")
    images = engine.ROOT / "objects" / ref["object"]
    if engine.digest(images) != ref["object"]:
        raise ValueError("migration checkpoint integrity failure")
    profile = ref.get("migration_profile")
    captured = json.loads((images / "migration-profile.json").read_text())
    if profile != captured:
        raise ValueError("migration profile differs from captured images")
    migration_compat.validate_profile(profile)
    engine.files_object(ref)
    target = Path(ref["files_source"])
    if not target.is_absolute() or not target.is_dir() or target.resolve() != target:
        raise ValueError("destination application directory must exist at the original canonical path")
    engine.verify(args)


def restore(args, engine):
    check(args, engine)
    expected = engine.read_ref(args.name)
    requested_identity = getattr(args, "expected_identity", None)
    if requested_identity is not None:
        from coordination import snapshot_identity
        if snapshot_identity(expected) != requested_identity:
            raise ValueError("local checkpoint changed after coordinator assignment")
    target = engine.snapshot_path(args.run)
    if target.exists():
        existing = engine.read_ref(args.run)
        if (existing.get("execution_branch") != args.run or existing.get("branched_from") != args.name
                or existing.get("object") != expected["object"] or existing.get("files_object") != expected["files_object"]
                or existing.get("migration_profile") != expected.get("migration_profile")):
            raise FileExistsError("conflicting migration destination branch")
    else:
        engine.fork_execution(SimpleNamespace(source=args.name, name=args.run))
    path = engine.ROOT / "runs" / (args.run + ".json")
    if path.exists():
        record = json.loads(path.read_text())
        lease = getattr(args, "lease_file", None)
        if lease is not None and record.get("lease_file") != str(Path(lease).resolve(strict=True)):
            raise RuntimeError("destination belongs to a different ownership lease")
        for field in ('release_file', 'release_token'):
            if record.get(field) != getattr(args, field, None):
                raise RuntimeError('destination belongs to a different group release')
        if record.get("state") in ("prepared", "running") and engine.branch_alive(record):
            print(f"migration destination already running: {args.run}")
            return
        raise RuntimeError("destination attempt already recorded; inspect status and use a fresh run name")
    engine.start_execution(SimpleNamespace(name=args.run, lease_file=getattr(args, "lease_file", None),
                                           release_file=getattr(args, 'release_file', None),
                                           release_token=getattr(args, 'release_token', None)))


def register(sub, engine):
    def export(args):
        print(migration_bundle.export_bundle(engine, args.name, args.destination))

    def load(args):
        print(migration_bundle.import_bundle(engine, args.archive))

    functions = {"migration-export": export, "migration-import": load,
                 "migration-check": lambda args: check(args, engine),
                 "migration-restore": lambda args: restore(args, engine),
                 "migration-source-status": lambda args: source_status(args, engine),
                 "migration-resume": lambda args: resume(args, engine)}
    for name, fn in functions.items():
        parser = sub.add_parser(name)
        if name == "migration-import":
            parser.add_argument("archive")
        else:
            parser.add_argument("name")
            if name == "migration-export":
                parser.add_argument("destination")
            elif name == "migration-restore":
                parser.add_argument("run")
                parser.add_argument("--lease-file", help="local coordinator-agent ownership lease")
                parser.add_argument("--expected-identity", help="coordinator-assigned checkpoint identity")
                parser.add_argument('--release-file', help='internal paused group restore gate')
                parser.add_argument('--release-token', help='internal group execution generation')
            elif name == "migration-resume":
                parser.add_argument("--destination-stopped", required=True, action="store_true")
        parser.set_defaults(fn=fn)
