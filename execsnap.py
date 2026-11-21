#!/usr/bin/env python3
"""Small Linux CRIU checkpoint store. Run with sufficient checkpoint privileges."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path(os.environ.get("EXECSNAP_STORE", ".execsnap")).resolve()


def command(*args):
    subprocess.run(args, check=True)


def work_directory(prefix):
    directory = ROOT / "operations"
    directory.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=directory))


def snapshot_path(name):
    if not name or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for c in name):
        raise ValueError("snapshot names must contain only letters, digits, hyphens, underscores")
    return ROOT / "refs" / name


def publish_ref(name, data):
    target = snapshot_path(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = ROOT / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="ref-", dir=staging)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        # Publish a complete file atomically, failing if the name already exists.
        os.link(path, target)
    finally:
        Path(path).unlink(missing_ok=True)


def inventory(folder):
    if not folder.is_dir():
        raise FileNotFoundError(folder)
    result = {}
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            raise ValueError("snapshot image symlinks are unsupported")
        if path.is_file():
            h = hashlib.sha256()
            with path.open("rb") as file:
                while chunk := file.read(1024 * 1024):
                    h.update(chunk)
            result[path.relative_to(folder).as_posix()] = {"bytes": path.stat().st_size, "sha256": h.hexdigest()}
    return result


def digest(folder):
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError("snapshot must be a real directory")
    h = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            raise ValueError("snapshot image symlinks are unsupported")
        if not path.is_file() and not path.is_dir():
            raise ValueError("snapshot contains an unsupported special file")
        if path.is_file():
            relative = path.relative_to(folder).as_posix().encode()
            h.update(len(relative).to_bytes(8, "big"))
            h.update(relative)
            h.update(path.stat().st_size.to_bytes(8, "big"))
            with path.open("rb") as source:
                while chunk := source.read(1024 * 1024):
                    h.update(chunk)
    return h.hexdigest()


def files_digest(folder, key=None):
    """Versioned identity for directory structure, permissions, and file contents."""
    if key is not None and not key.startswith("v2-"):
        return digest(folder)  # Older filesystem snapshots retain their identity.
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError("filesystem snapshot must be a real directory")
    h = hashlib.sha256(b"execsnap-files-v2\0")
    for path in sorted(folder.rglob("*")):
        mode = path.lstat().st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise ValueError("filesystem snapshot contains a link or special file")
        relative = path.relative_to(folder).as_posix().encode()
        h.update((b"d" if stat.S_ISDIR(mode) else b"f") + len(relative).to_bytes(8, "big") + relative)
        h.update(stat.S_IMODE(mode).to_bytes(4, "big"))
        if stat.S_ISREG(mode):
            h.update(path.stat().st_size.to_bytes(8, "big"))
            with path.open("rb") as source:
                while chunk := source.read(1024 * 1024):
                    h.update(chunk)
    return "v2-" + h.hexdigest()


def valid_files_key(key):
    candidate = key[3:] if isinstance(key, str) and key.startswith("v2-") else key
    return isinstance(candidate, str) and len(candidate) == 64 and all(c in "0123456789abcdef" for c in candidate)


def files_object(data):
    key = data.get("files_object")
    if key is None:
        return None
    if not valid_files_key(key):
        raise ValueError("invalid filesystem object identifier")
    folder = ROOT / "files" / key
    if files_digest(folder, key) != key:
        raise ValueError("filesystem snapshot integrity verification failed")
    return folder


def capture_files(source):
    if Path(source).is_symlink():
        raise ValueError("filesystem source must be a real directory")
    source = Path(source).resolve(strict=True)
    if not source.is_dir():
        raise ValueError("filesystem source must be a real directory")
    if source == ROOT or ROOT in source.parents or source in ROOT.parents:
        raise ValueError("filesystem source must not contain or be inside the snapshot store")
    staging = ROOT / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="files-", dir=staging))
    try:
        for path in sorted(source.rglob("*")):
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise ValueError("filesystem source contains a link or special file")
            dest = tmp / path.relative_to(source)
            if path.is_dir():
                dest.mkdir(exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest, follow_symlinks=False)
        key = files_digest(tmp)
        target = ROOT / "files" / key
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if files_digest(target, key) != key:
                raise ValueError("existing filesystem object is corrupt")
        else:
            tmp.rename(target)
        return key
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)


def checkpoint(args):
    if args.pid <= 1:
        raise ValueError("checkpoint PID must be greater than 1")
    if sys.platform != "linux":
        raise RuntimeError("checkpoint requires Linux")
    if shutil.which("criu") is None:
        raise RuntimeError("CRIU is required: install criu on Linux")
    ref = snapshot_path(args.name)
    ref.parent.mkdir(parents=True, exist_ok=True)
    if ref.exists():
        raise FileExistsError(f"snapshot already exists: {args.name}")
    staging = ROOT / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="dump-", dir=staging))
    try:
        work = work_directory("dump-")
        command("criu", "dump", "-t", str(args.pid), "-D", str(tmp), "-W", str(work), "--shell-job", "--leave-running")
        if not (tmp / "inventory.img").is_file() or (tmp / "inventory.img").stat().st_size == 0:
            raise ValueError("CRIU produced no nonempty inventory.img; checkpoint rejected")
        key = digest(tmp)
        target = ROOT / "objects" / key
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if digest(target) != key:
                raise ValueError("existing snapshot object is corrupt; checkpoint rejected")
            shutil.rmtree(tmp)
        else:
            tmp.rename(target)
        metadata = {"object": key, "pid": args.pid, "created_at": time.time()}
        if getattr(args, "files", None):
            metadata["files_object"] = capture_files(args.files)
            metadata["files_source"] = str(Path(args.files).resolve())
        publish_ref(args.name, metadata)
        print(f"{args.name} {key}")
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)


def read_ref(name):
    data = json.loads(snapshot_path(name).read_text())
    key = data.get("object") if isinstance(data, dict) else None
    if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise ValueError("invalid object identifier in snapshot reference")
    files_key = data.get("files_object")
    if files_key is not None and not valid_files_key(files_key):
        raise ValueError("invalid filesystem object identifier in snapshot reference")
    return data


def restore(args):
    if sys.platform != "linux":
        raise RuntimeError("restore requires Linux")
    obj = ROOT / "objects" / read_ref(args.name)["object"]
    if not obj.is_dir():
        raise FileNotFoundError(obj)
    if digest(obj) != obj.name:
        raise ValueError("checkpoint integrity verification failed")
    if "files_object" in read_ref(args.name):
        files_object(read_ref(args.name))
    work = work_directory("restore-")
    images = work / "images"
    shutil.copytree(obj, images)
    if digest(images) != obj.name:
        raise ValueError("restore copy integrity verification failed")
    command("criu", "restore", "-D", str(images), "-W", str(work),
            "--pidfile", str(work / "pid"), "--shell-job", "--restore-detached")
    print(f"restored {args.name}; diagnostics={work}")


def doctor(args):
    if sys.platform != "linux":
        raise RuntimeError("Linux is required for execution; store commands work on this platform")
    if shutil.which("criu") is None:
        raise RuntimeError("CRIU is not installed")
    command("criu", "--version")
    command("criu", "check")
    print("CRIU prerequisite check passed; workload compatibility still requires a live test")


def branch(args):
    data = read_ref(args.source)
    obj = ROOT / "objects" / data["object"]
    if not obj.is_dir() or digest(obj) != data["object"]:
        raise ValueError("source checkpoint is missing or corrupt")
    files_object(data)
    publish_ref(args.name, {**data, "branched_from": args.source, "created_at": time.time()})
    print(f"{args.name} -> {data['object']}")


def diff(args):
    left, right = read_ref(args.left), read_ref(args.right)
    for data in (left, right):
        if digest(ROOT / "objects" / data["object"]) != data["object"]:
            raise ValueError("checkpoint integrity verification failed")
    a = inventory(ROOT / "objects" / left["object"])
    b = inventory(ROOT / "objects" / right["object"])
    left_files, right_files = files_object(left), files_object(right)
    fa = inventory(left_files) if left_files else {}
    fb = inventory(right_files) if right_files else {}
    print(json.dumps({"same_checkpoint": left["object"] == right["object"],
                      "added": sorted(b.keys() - a.keys()),
                      "removed": sorted(a.keys() - b.keys()),
                      "changed": sorted(k for k in a.keys() & b.keys() if a[k] != b[k]),
                      "left_bytes": sum(v["bytes"] for v in a.values()),
                      "right_bytes": sum(v["bytes"] for v in b.values()),
                      "filesystem": {"added": sorted(fb.keys() - fa.keys()),
                                     "removed": sorted(fa.keys() - fb.keys()),
                                     "changed": sorted(k for k in fa.keys() & fb.keys() if fa[k] != fb[k])}}, indent=2))


def run(args):
    if sys.platform != "linux":
        raise RuntimeError("run requires Linux")
    snapshot_path(args.name)
    if not args.program:
        raise ValueError("specify a command after --")
    program = args.program[1:] if args.program[0] == "--" else args.program
    if not program:
        raise ValueError("specify a command after --")
    logs = ROOT / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / f"{args.name}.log").open("x") as output:
        process = subprocess.Popen(program, stdin=subprocess.DEVNULL, stdout=output,
                                   stderr=subprocess.STDOUT, start_new_session=True)
    print(f"pid={process.pid} log={logs / (args.name + '.log')}")


def list_refs(args):
    refs = ROOT / "refs"
    if refs.exists():
        for ref in sorted(refs.iterdir()):
            if ref.is_file():
                print(f"{ref.name} {read_ref(ref.name)['object']}")


def verify(args):
    key = read_ref(args.name)["object"]
    obj = ROOT / "objects" / key
    if not obj.is_dir():
        raise FileNotFoundError(obj)
    if digest(obj) != key:
        raise ValueError("checkpoint integrity verification failed")
    files_object(read_ref(args.name))
    print(f"verified {args.name} {key}")


def inspect_snapshot(args):
    data = read_ref(args.name)
    obj = ROOT / "objects" / data["object"]
    if digest(obj) != data["object"]:
        raise ValueError("checkpoint integrity verification failed")
    files = inventory(obj)
    source_files = files_object(data)
    print(json.dumps({"name": args.name, "metadata": data, "files": files,
                      "filesystem_files": inventory(source_files) if source_files else {},
                      "total_bytes": sum(item["bytes"] for item in files.values())}, indent=2))


def audit_store():
    errors, references, objects = [], {}, {}
    refs_dir, objects_dir = ROOT / "refs", ROOT / "objects"
    for ref in sorted(refs_dir.iterdir()) if refs_dir.exists() else []:
        try:
            if ref.is_symlink() or not ref.is_file():
                raise ValueError("reference must be a regular file")
            references[ref.name] = read_ref(ref.name)["object"]
        except (OSError, ValueError) as exc:
            errors.append({"reference": ref.name, "error": str(exc)})
    for obj in sorted(objects_dir.iterdir()) if objects_dir.exists() else []:
        try:
            if digest(obj) != obj.name:
                raise ValueError("object hash does not match directory name")
            objects[obj.name] = "valid"
        except (OSError, ValueError) as exc:
            objects[obj.name] = "invalid"
            errors.append({"object": obj.name, "error": str(exc)})
    for name, key in references.items():
        if key not in objects:
            errors.append({"reference": name, "error": "referenced object is missing", "object": key})
    files_dir = ROOT / "files"
    files = {}
    for obj in sorted(files_dir.iterdir()) if files_dir.exists() else []:
        try:
            if files_digest(obj, obj.name) != obj.name:
                raise ValueError("filesystem object hash mismatch")
            files[obj.name] = "valid"
        except (OSError, ValueError) as exc:
            files[obj.name] = "invalid"
            errors.append({"filesystem_object": obj.name, "error": str(exc)})
    file_refs = set()
    for name in references:
        data = read_ref(name)
        key = data.get("files_object")
        if key:
            file_refs.add(key)
            if key not in files:
                errors.append({"reference": name, "error": "filesystem object is missing", "filesystem_object": key})
    return {"ok": not errors, "references": references, "objects": objects,
            "unreferenced_objects": sorted(set(objects) - set(references.values())),
            "filesystem_objects": files, "unreferenced_filesystem_objects": sorted(set(files) - file_refs), "errors": errors}


def checkout(args):
    folder = files_object(read_ref(args.name))
    if folder is None:
        raise ValueError("this checkpoint has no filesystem snapshot")
    destination = Path(args.destination).resolve()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    shutil.copytree(folder, destination)
    print(f"materialized {args.name} at {destination}")


def fsck(args):
    report = audit_store()
    print(json.dumps(report, indent=2))
    if not report["ok"]:
        raise RuntimeError("store integrity check failed")


def main():
    parser = argparse.ArgumentParser(description="Content addressed Linux process checkpoints")
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("checkpoint"); p.add_argument("pid", type=int); p.add_argument("name"); p.add_argument("--files", help="directory to capture separately"); p.set_defaults(fn=checkpoint)
    p = sub.add_parser("restore"); p.add_argument("name"); p.set_defaults(fn=restore)
    p = sub.add_parser("branch"); p.add_argument("source"); p.add_argument("name"); p.set_defaults(fn=branch)
    p = sub.add_parser("diff"); p.add_argument("left"); p.add_argument("right"); p.set_defaults(fn=diff)
    p = sub.add_parser("run"); p.add_argument("name"); p.add_argument("program", nargs=argparse.REMAINDER); p.set_defaults(fn=run)
    p = sub.add_parser("list"); p.set_defaults(fn=list_refs)
    p = sub.add_parser("verify"); p.add_argument("name"); p.set_defaults(fn=verify)
    p = sub.add_parser("doctor"); p.set_defaults(fn=doctor)
    p = sub.add_parser("inspect"); p.add_argument("name"); p.set_defaults(fn=inspect_snapshot)
    p = sub.add_parser("fsck"); p.set_defaults(fn=fsck)
    p = sub.add_parser("checkout"); p.add_argument("name"); p.add_argument("destination"); p.set_defaults(fn=checkout)
    args = parser.parse_args()
    try:
        args.fn(args)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"error: {exc}\n")


if __name__ == "__main__":
    main()
