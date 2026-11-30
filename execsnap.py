#!/usr/bin/env python3
"""Small Linux CRIU checkpoint store. Run with sufficient checkpoint privileges."""
import argparse
import branch_runtime
import hashlib
import json
import os
from pathlib import Path
import shutil
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time

from private_copy import PrivateCopier

ROOT = Path(os.environ.get("EXECSNAP_STORE", ".execsnap")).resolve()
SIGSTOP = getattr(signal, "SIGSTOP", 19)
SIGCONT = getattr(signal, "SIGCONT", 18)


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


def sync_directory(path):
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish_object(staged, target):
    # Flush children before their directory entries, then persist the rename.
    if os.name == "posix":
        for directory, _, files in os.walk(staged, topdown=False):
            for name in files:
                with (Path(directory) / name).open("rb") as image:
                    os.fsync(image.fileno())
            sync_directory(directory)
    staged.rename(target)
    sync_directory(target.parent)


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
        sync_directory(ROOT)
        sync_directory(ROOT.parent)
        os.link(path, target)
        sync_directory(target.parent)
    finally:
        Path(path).unlink(missing_ok=True)


def inventory(folder, *, include_tree=False):
    if not folder.is_dir():
        raise FileNotFoundError(folder)
    result = {}
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            raise ValueError("snapshot image symlinks are unsupported")
        key = path.relative_to(folder).as_posix()
        if include_tree:
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                result[key] = {"kind": "directory", "mode": stat.S_IMODE(mode)}
                continue
            if not stat.S_ISREG(mode):
                raise ValueError(f"unsupported workspace entry: {key}")
        if path.is_file():
            h = hashlib.sha256()
            with path.open("rb") as file:
                while chunk := file.read(1024 * 1024):
                    h.update(chunk)
            result[key] = {"bytes": path.stat().st_size, "sha256": h.hexdigest()}
            if include_tree:
                result[key].update(kind="file", mode=stat.S_IMODE(mode))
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
    return store_files_tree(source)


def store_files_tree(source):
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
        for path in reversed(sorted(source.rglob("*"))):
            if path.is_dir():
                shutil.copymode(path, tmp / path.relative_to(source))
        key = files_digest(tmp)
        target = ROOT / "files" / key
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if files_digest(target, key) != key:
                raise ValueError("existing filesystem object is corrupt")
        else:
            publish_object(tmp, target)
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
    rounds = getattr(args, "pre_dump_rounds", 0)
    if type(rounds) is not int or not 0 <= rounds <= 8:
        raise ValueError("--pre-dump-rounds must be between 0 and 8")
    if rounds and getattr(args, "namespace_dir", None):
        raise ValueError("pre-copy requires a host-namespace workload")
    parent = getattr(args, "parent", None)
    if parent and not getattr(args, "live_workspace", None):
        if not getattr(args, "branch_files", None):
            raise ValueError("--parent requires --branch-files")
        base, _, _ = delta_parent(parent)
        args.original = str(Path(args.branch_files).resolve(strict=True))
        if base.get("files_source") != args.original:
            raise ValueError("incremental checkpoint data path differs from parent")
        args.incremental = True
        if delta_path(args.name).exists():
            raise FileExistsError("delta already exists")
    ref = snapshot_path(args.name)
    ref.parent.mkdir(parents=True, exist_ok=True)
    if ref.exists():
        raise FileExistsError(f"snapshot already exists: {args.name}")
    staging = ROOT / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="dump-", dir=staging))
    try:
        work = work_directory("dump-")
        backend = ["criu"]
        extra = []
        live = getattr(args, "live_workspace", None)
        if getattr(args, "branch_files", None):
            live = Path(args.branch_files).resolve(strict=True)
            if not live.is_dir() or live == ROOT or ROOT in live.parents or live in ROOT.parents:
                raise ValueError("branch files must be a directory separate from the store")
        elif getattr(args, "namespace_dir", None):
            # nsenter pins the same proc directory used to identify this generation.
            # Enter all four namespaces so child images can use the same start path.
            ns = f"/proc/{os.getpid()}/fd/{args.namespace_dir}/ns"
            backend = ["nsenter", f"--mount={ns}/mnt", f"--pid={ns}/pid",
                       f"--net={ns}/net", f"--ipc={ns}/ipc", "--", "criu"]
        elif live:
            backend = ["criu-ns"]
        migration = getattr(args, "migration", False)
        capture_tree = getattr(args, "tree", False)
        hook_commands = []
        if migration:
            import migration_compat
            migration_compat.capture_profile(args.pid)
            hook_commands.append(shlex.join([sys.executable, str(Path(migration_compat.__file__).resolve()),
                                             str(args.pid), str(tmp / "migration-profile.json")]))
        if capture_tree:
            import process_tree
            process_tree.describe(args.pid)
            hook_commands.append(shlex.join([sys.executable, str(Path(process_tree.__file__).resolve()),
                                             str(args.pid), str(tmp / "execsnap-tree.json")]))
        if live:
            frozen = work / "frozen-files"
            hook_commands.append(shlex.join(["cp", "-a", "--", str(live), str(frozen)]))
        if hook_commands:
            hook = work / "capture-files"
            hook.write_text(
                '#!/bin/sh\nset -eu\n[ "$CRTOOLS_SCRIPT_ACTION" = post-dump ] || exit 0\n'
                + "\n".join(hook_commands) + "\n")
            hook.chmod(0o700)
            extra = ["--action-script", shlex.quote(str(hook))]
        previous = None
        if rounds:
            import precopy
            options, previous = precopy.prepare(sys.modules[__name__], args.pid, tmp, work, rounds)
            extra.extend(options)
        command(*backend, "dump", "-t", str(args.pid), "-D", str(tmp), "-W", str(work),
                "--shell-job", "--leave-stopped" if migration or getattr(args, "keep_stopped", False) else "--leave-running", *extra)
        checkpoint_proof = getattr(args, "checkpoint_proof", None)
        if checkpoint_proof is not None:
            (tmp / "execsnap-group.json").write_text(json.dumps(checkpoint_proof, sort_keys=True))
        captured_profile = getattr(args, 'captured_migration_profile', None)
        if captured_profile is not None:
            (tmp / 'migration-profile.json').write_text(json.dumps(captured_profile, sort_keys=True))
        if previous is not None:
            precopy.materialize(tmp, previous)
        if not (tmp / "inventory.img").is_file() or (tmp / "inventory.img").stat().st_size == 0:
            raise ValueError("CRIU produced no nonempty inventory.img; checkpoint rejected")
        if migration:
            state = Path(f"/proc/{args.pid}/stat").read_bytes().rsplit(b")", 1)[1].split()[0]
            if state not in (b"T", b"t"):
                raise RuntimeError("migration source was not left stopped")
        key = digest(tmp)
        if live and getattr(args, "incremental", False):
            save_delta(args.name, args.parent, tmp, frozen, {
                "object": key, "files_object": files_digest(frozen), "pid": args.pid,
                "files_source": args.original, "branched_from": args.parent,
                "created_at": time.time()})
            shutil.rmtree(frozen)
            return
        target = ROOT / "objects" / key
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if digest(target) != key:
                raise ValueError("existing snapshot object is corrupt; checkpoint rejected")
            shutil.rmtree(tmp)
        else:
            publish_object(tmp, target)
        metadata = {"object": key, "pid": args.pid, "created_at": time.time()}
        if migration or captured_profile is not None:
            metadata["migration_profile"] = json.loads((target / "migration-profile.json").read_text())
        if checkpoint_proof is not None:
            metadata["distributed_checkpoint"] = checkpoint_proof
        if capture_tree:
            metadata["process_tree"] = json.loads((target / "execsnap-tree.json").read_text())
        if live:
            if not frozen.is_dir() or frozen.is_symlink():
                raise ValueError("CRIU did not capture the frozen workspace")
            metadata.update(files_object=store_files_tree(frozen), files_source=getattr(args, "original", str(live)))
            if getattr(args, "parent", None):
                metadata["branched_from"] = args.parent
        elif getattr(args, "files", None):
            metadata["files_object"] = capture_files(args.files)
            metadata["files_source"] = str(Path(args.files).resolve())
        publish_ref(args.name, metadata)
        print(f"{args.name} {key}")
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)


def checkpoint_branch(args):
    snapshot_path(args.run)
    _, run = run_metadata(args.run)
    if run.get("isolation_mode") == "independent":
        if run.get("state") != "running" or not branch_alive(run):
            raise ValueError("independent branch is not running")
        source = Path(run["workspace_path"])
    elif run.get("isolation_mode") != "criu-ns-pid-mount" or not run.get("workspace"):
        raise ValueError("a restored branch with an attached workspace is required")
    else:
        source, _, _, _ = workspace_base(run["workspace"])
    parent = read_ref(run["snapshot"])
    original = parent.get("files_source")
    pid = run["workload_pid"]
    if (not original or original != run.get("workspace_target") or not process_alive(pid)
            or not workspace_visible(pid, source, Path(original))):
        raise ValueError("live branch workspace mount could not be verified")
    options = argparse.Namespace(pid=pid, name=args.name, live_workspace=source,
                                 original=original, parent=run["snapshot"],
                                 incremental=getattr(args, "incremental", False))
    options.keep_stopped = getattr(args, "keep_stopped", False)
    options.checkpoint_proof = getattr(args, "checkpoint_proof", None)
    if options.checkpoint_proof is not None:
        import migration_compat
        options.captured_migration_profile = migration_compat.capture_group_profile(run)
    if run.get("isolation_mode") == "independent":
        procfd = os.open(f"/proc/{pid}", os.O_DIRECTORY)
        try:
            if not branch_alive(run):
                raise ValueError("branch identity changed")
            status = Path(f"/proc/self/fd/{procfd}/status").read_text()
            inner = [int(line.split()[-1]) for line in status.splitlines() if line.startswith("NSpid:")]
            if len(inner) != 1 or inner[0] <= 1:
                raise ValueError("cannot identify branch namespace PID")
            options.pid = inner[0]
            options.namespace_dir = procfd
            checkpoint(options)
        finally:
            os.close(procfd)
    else:
        checkpoint(options)


def delta_parent(name):
    ref = read_ref(name)
    images = ROOT / "objects" / ref["object"]
    files = files_object(ref)
    if files is None or digest(images) != ref["object"]:
        raise ValueError("incremental checkpoint requires a verified parent with captured files")
    return ref, images, files


def delta_path(name):
    snapshot_path(name)
    return ROOT / "deltas" / (name + ".zip")


def check_delta(name):
    archive = delta_path(name)
    details = {}
    with tempfile.TemporaryDirectory(prefix="execsnap-verify-") as temporary:
        meta, _, _ = reconstruct_archive(archive, Path(temporary), timings=details)
    return {"parent": meta["branched_from"], "object": meta["object"],
            "files_object": meta["files_object"], "archive_bytes": archive.stat().st_size,
            "archive_layout": details["archive_layout"]}


def verify_delta(args):
    print(json.dumps(check_delta(args.delta), indent=2))


def write_checkpoint_archive(archive, parent, images, files, metadata, *, shared_blocks=False):
    from incremental import write_delta
    base, old_images, old_files = delta_parent(parent)
    header = {"parent": parent, "parent_images": base["object"],
              "parent_files": base["files_object"], "revision": metadata}
    return write_delta(archive, {"images": (old_images, images), "files": (old_files, files)}, header,
                       ROOT / "blocks" if shared_blocks else None)


def publish_delta(archive, target):
    if os.name == "posix":
        with archive.open("rb") as completed:
            os.fsync(completed.fileno())
    sync_directory(ROOT)
    os.link(archive, target)
    sync_directory(target.parent)


def save_delta(name, parent, images, files, metadata, *, shared_blocks=False):
    target = delta_path(name)
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as staging:
        archive = Path(staging) / "delta.zip"
        options = {"shared_blocks": True} if shared_blocks else {}
        shared, changed = write_checkpoint_archive(archive, parent, images, files, metadata, **options)
        with tempfile.TemporaryDirectory(dir=target.parent) as verify_work:
            reconstruct_archive(archive, Path(verify_work))
        publish_delta(archive, target)
    print(f"incremental {name}: reused {shared} bytes, stored {changed} changed bytes")


def reconstruct_checkpoint(delta, work, *, timings=None):
    return reconstruct_archive(delta_path(delta), work, timings=timings)


def reconstruct_archive(archive, work, *, timings=None):
    import zipfile
    import zlib
    from incremental import ARCHIVE_VERSION, expand_delta
    if archive.is_symlink() or not archive.is_file():
        raise ValueError(f"expected a regular delta archive: {archive}")
    start = time.perf_counter_ns()
    images, files = work / "images", work / "files"
    try:
        with zipfile.ZipFile(archive) as src:
            header = json.loads(src.read("header"))
            version = header["version"]
            if type(version) is not int or version not in (1, 2, 3, 4):
                raise ValueError(f"unsupported delta version: {version}")
            base, old_images, old_files = delta_parent(header["parent"])
            if (header["parent_images"], header["parent_files"]) != (base["object"], base["files_object"]):
                raise ValueError("incremental parent mismatch")
            meta = header["revision"]
            if meta.get("files_source") != base.get("files_source") or meta.get("branched_from") != header["parent"]:
                raise ValueError("incremental revision metadata does not match parent")
            parent_done = time.perf_counter_ns()
            images.mkdir()
            files.mkdir()
            if version == 4:
                from incremental import read_block
                declared = header.get("blocks")
                if not isinstance(declared, list) or len(declared) != len(set(declared)):
                    raise ValueError("invalid shared delta block list")
                used = {patch[0] for entry in json.loads(src.read("manifest"))
                        if entry[3] is not None for patch in entry[3][1]}
                if used != set(declared):
                    raise ValueError("shared delta block list mismatch")
                for member in declared:
                    read_block(ROOT / "blocks", member)
            copy_counts = expand_delta(src, version, {"images": (old_images, images), "files": (old_files, files)},
                                       ROOT / "blocks" if version == 4 else None)
            members = src.infolist()
        expand_done = time.perf_counter_ns()
        if digest(images) != meta["object"] or files_digest(files) != meta["files_object"]:
            raise ValueError("reconstructed snapshot failed integrity verification")
    except (zipfile.BadZipFile, KeyError, IndexError, TypeError, AttributeError,
            OverflowError, EOFError, zlib.error, RuntimeError) as exc:
        raise ValueError(f"invalid delta archive {archive.name}: {exc}") from exc
    if timings is not None:
        finished = time.perf_counter_ns()
        payload = [member for member in members if member.filename not in ("header", "manifest")]
        payload_count = len(declared) if version == 4 else len(payload)
        payload_bytes = (sum((ROOT / "blocks" / member[7:]).stat().st_size for member in declared)
                         if version == 4 else sum(member.file_size for member in payload))
        timings.update(parent_verify_ms=(parent_done-start)/1e6,
                       reconstruct_ms=(expand_done-parent_done)/1e6,
                       child_verify_ms=(finished-expand_done)/1e6,
                       total_ms=(finished-start)/1e6, parent_file_copies=copy_counts,
                       revision={"parent_images": base["object"], "parent_files": base["files_object"],
                                 "object": meta["object"], "files_object": meta["files_object"]},
                       archive_layout={"version": version, "payload_members": payload_count,
                                       "changed_bytes": payload_bytes})
    return meta, images, files


def repack_delta(args):
    source = delta_path(args.delta)
    target = delta_path(args.name)
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"delta already exists: {args.name}")
    with tempfile.TemporaryDirectory(prefix="repack-", dir=source.parent) as staging:
        archive = Path(staging) / "packed.zip"
        with tempfile.TemporaryDirectory(dir=staging) as original_tree:
            meta, images, files = reconstruct_archive(source, Path(original_tree))
            options = {"shared_blocks": True} if getattr(args, "shared_blocks", False) else {}
            write_checkpoint_archive(archive, meta["branched_from"], images, files, meta, **options)
        # Use the restore reader to check the staged archive before publication.
        with tempfile.TemporaryDirectory(dir=staging) as packed_tree:
            checked, _, _ = reconstruct_archive(archive, Path(packed_tree))
            if checked != meta:
                raise ValueError("repacked delta has different revision metadata")
        publish_delta(archive, target)
    print(f"repacked {args.delta} as {args.name} (verified {meta['object']})")


def measure_reconstruction(name, report):
    sample = {}
    with tempfile.TemporaryDirectory(dir=ROOT, prefix="bench-") as scratch:
        meta, images, files = reconstruct_checkpoint(name, Path(scratch), timings=sample)
        revision = sample.pop("revision")
        layout = sample.pop("archive_layout")
        if not report["samples"]:
            payload = sum(p.stat().st_size for tree in (images, files)
                          for p in tree.rglob("*") if p.is_file())
            report.update(parent=meta["branched_from"], reconstructed_bytes=payload, archive_layout=layout)
    report["samples"].append(sample)
    return revision


def benchmark_delta(args):
    import statistics
    if args.runs < 1:
        raise ValueError("--runs must be at least 1")
    names = [args.delta]
    compare = getattr(args, "compare", None)
    if compare is not None:
        if compare == args.delta:
            raise ValueError("--compare requires two different archive names")
        names.append(compare)
    reports = {name: {"delta": name, "runs": args.runs, "archive_bytes": delta_path(name).stat().st_size,
                      "samples": []} for name in names}
    identity = None
    for index in range(args.runs):
        # Alternate which archive runs first. Each measurement gets a fresh directory.
        for name in (names if index % 2 == 0 else reversed(names)):
            revision = measure_reconstruction(name, reports[name])
            if identity is not None and identity != revision:
                raise ValueError("benchmark archives must have the same parent and child hashes")
            identity = revision
    for report in reports.values():
        report["median_total_ms"] = statistics.median(s["total_ms"] for s in report["samples"])
        report["median_reconstruct_ms"] = statistics.median(s["reconstruct_ms"] for s in report["samples"])
    baseline = reports[args.delta]
    if compare is None:
        print(json.dumps(baseline, indent=2))
        return
    candidate = reports[compare]
    paired_savings = [a["reconstruct_ms"] - b["reconstruct_ms"]
                      for a, b in zip(baseline["samples"], candidate["samples"])]
    print(json.dumps({"revision": identity, "baseline": baseline, "candidate": candidate,
                      "median_paired_reconstruct_saving_ms": statistics.median(paired_savings)},
                     indent=2))


def expand_checkpoint(args):
    if snapshot_path(args.name).exists():
        raise FileExistsError(f"revision already exists: {args.name}")
    staging = ROOT / "staging"
    staging.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=staging) as tmp:
        meta, images, files = reconstruct_checkpoint(args.delta, Path(tmp))
        store_files_tree(files)
        target = ROOT / "objects" / meta["object"]
        if target.exists():
            if digest(target) != meta["object"]:
                raise ValueError("stored image object failed verification")
        else:
            publish_object(images, target)
        publish_ref(args.name, meta)
    print(f"expanded {args.delta} as {args.name}")


def restore_delta(args):
    entered = time.perf_counter_ns()
    if sys.platform != "linux":
        raise RuntimeError("restore-delta requires Linux")
    work = work_directory("restore-delta-")
    print(f"delta restore directory={work}", flush=True)
    timings = {} if getattr(args, "trace", False) else None
    meta, images, files = reconstruct_checkpoint(args.delta, work, timings=timings)
    original = meta.get("files_source")
    if not isinstance(original, str):
        raise ValueError("delta lacks an original application data path")
    target = Path(original)
    if (not target.is_absolute() or target.resolve() != target or not target.is_dir()
            or target == Path(target.anchor) or target == ROOT or target in ROOT.parents
            or ROOT in target.parents):
        raise ValueError("invalid workspace mount destination")
    launch_start = time.perf_counter_ns()
    pid = restore_images(args.delta, work, images, True, (files, target))
    if timings is not None:
        trace = {"delta": args.delta, "handler_enter_ns": entered,
                 "launch_start_ns": launch_start, "launch_return_ns": time.perf_counter_ns(),
                 "verification_and_reconstruction_ms": timings}
        (work / "timing.json").write_text(json.dumps(trace, indent=2) + "\n")
    return pid


def checkpoint_run(args):
    metadata_path = ROOT / "runs" / f"{args.run}.json"
    if not metadata_path.is_file():
        raise FileNotFoundError(f"run metadata not found: {args.run}")
    metadata = json.loads(metadata_path.read_text())
    pid = metadata.get("workload_pid")
    if not isinstance(pid, int):
        raise ValueError("run metadata has no valid workload PID")
    if metadata.get("isolated"):
        raise RuntimeError(
            "this run uses a nested PID namespace and is not checkpointable on this CRIU setup; "
            "launch it with --checkpointable instead"
        )
    checkpoint(argparse.Namespace(pid=pid, name=args.name, files=args.files))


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
    if read_ref(args.name).get("backend") == "docker":
        raise ValueError("use container-restore for Docker checkpoints")
    obj = ROOT / "objects" / read_ref(args.name)["object"]
    if not obj.is_dir():
        raise FileNotFoundError(obj)
    if digest(obj) != obj.name:
        raise ValueError("checkpoint integrity verification failed")
    if "files_object" in read_ref(args.name):
        files_object(read_ref(args.name))
    work = work_directory("restore-")
    images = work / "images"
    shutil.copytree(obj, images, copy_function=PrivateCopier().copy_file)
    if digest(images) != obj.name:
        raise ValueError("restore copy integrity verification failed")
    return restore_images(args.name, work, images, getattr(args, "sandbox", False),
                          getattr(args, "binding", None))


def restore_images(name, work, images, sandbox, binding):
    restore_command = ["criu", "restore", "-D", str(images), "-W", str(work),
                       "--pidfile", str(work / "pid"), "--shell-job", "--restore-detached"]
    if sandbox:
        criu_ns = shutil.which("criu-ns")
        if criu_ns is None:
            raise RuntimeError("sandboxed restore requires the CRIU criu-ns wrapper")
        # criu-ns supplies a pseudo-init and remounts /proc, so the restored
        # tree survives after the wrapper exits and can be dumped again.
        restore_command = [criu_ns] + restore_command[1:]
        if not os.isatty(0):
            # Detached workers have no controlling terminal. criu-ns tries
            # to claim stdin as one whenever --shell-job is present.
            restore_command.remove("--shell-job")
    if binding:
        source, target = binding
        # Only the mount namespace changes here. criu-ns still reports the
        # restored PID from the host PID namespace.
        restore_command = [
            "unshare", "--mount", "--propagation", "private", "--",
            "/bin/sh", "-ec",
            'mount --bind "$1" "$2"; test "$1" -ef "$2"; shift 2; exec "$@"',
            "execsnap-restore", str(source), str(target), *restore_command,
        ]
    command(*restore_command)
    pid_file = work / "pid"
    pid = int(pid_file.read_text().strip()) if pid_file.is_file() else None
    if sandbox and (pid is None or pid <= 1):
        raise RuntimeError(f"sandboxed restore did not report a workload PID; diagnostics={work}")
    print(f"restored {name}; diagnostics={work}")
    return pid


def run_metadata(name):
    snapshot_path(name)
    path = ROOT / "runs" / f"{name}.json"
    if not path.is_file():
        raise FileNotFoundError(f"run metadata not found: {name}")
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError(f"invalid run metadata: {name}")
    return path, data


def process_alive(pid):
    if not isinstance(pid, int) or pid <= 1:
        return False
    if sys.platform == "linux":
        return Path(f"/proc/{pid}").exists()
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def fork_execution(args):
    snapshot_path(args.name)
    if (ROOT / "runs" / f"{args.name}.json").exists() or (ROOT / "logs" / f"{args.name}.log").exists():
        raise FileExistsError(f"run name already used: {args.name}")
    ref = read_ref(args.source)
    if ref.get("backend") == "docker":
        raise ValueError("use container-restore for Docker checkpoints")
    if not ref.get("files_object") or not ref.get("files_source"):
        raise ValueError("independent branches require a snapshot with captured files")
    if digest(ROOT / "objects" / ref["object"]) != ref["object"]:
        raise ValueError("source checkpoint is corrupt")
    files_object(ref)
    publish_ref(args.name, {**ref, "execution_branch": args.name, "branched_from": args.source,
                            "created_at": time.time()})


def write_runtime(path, record, *, exclusive=False):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            staged.unlink()
            raise
    try:
        if exclusive:
            os.link(staged, path)
        else:
            os.replace(staged, path)
        sync_directory(path.parent)
    finally:
        staged.unlink(missing_ok=True)


def branch_alive(record):
    try:
        return branch_runtime.identity(record["workload_pid"]) == record["identity"]
    except (FileNotFoundError, ProcessLookupError):
        return False


def start_execution(args):
    import select
    ref = read_ref(args.name)
    if ref.get("execution_branch") != args.name:
        raise ValueError("start requires an execution branch created with fork")
    if sys.platform != "linux" or not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise RuntimeError("start requires Linux with pidfd support")
    for binary in ("criu", "unshare", "mount"):
        if not shutil.which(binary):
            raise RuntimeError(f"missing branch prerequisite: {binary}")
    lease_file = getattr(args, "lease_file", None)
    if lease_file is not None:
        lease_file = str(Path(lease_file).resolve(strict=True))
        branch_runtime.check_lease(lease_file)
    release_file = getattr(args, 'release_file', None)
    release_token = getattr(args, 'release_token', None)
    if release_file is not None:
        from coordination import name
        name(release_token)
        release_file = Path(release_file).absolute()
        if (lease_file is None or release_file.parent.resolve(strict=True) != Path(lease_file).parent
                or release_file.exists() or release_file.is_symlink()):
            raise ValueError('group release file must be new and beside its ownership lease')
        release_file = str(release_file)
    target = Path(ref["files_source"])
    if (not target.is_absolute() or target.resolve(strict=True) != target or not target.is_dir()
            or target == ROOT or target in ROOT.parents or ROOT in target.parents):
        raise ValueError("invalid application data mount point")
    runs = ROOT / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    path = runs / f"{args.name}.json"
    if path.exists() or (ROOT / "logs" / f"{args.name}.log").exists():
        raise FileExistsError(f"run name already used: {args.name}")
    work = work_directory("branch-")
    record = {"name": args.name, "snapshot": args.name, "restored_from": ref["branched_from"],
              "state": "starting", "isolation_mode": "independent", "isolated": True,
              "workspace": args.name, "workspace_path": str(work / "data"),
              "workspace_target": str(target), "outcome_file": str(work / "outcome.json"), "created_at": time.time()}
    # An immutable branch name gets one execution attempt. Concurrent starts lose here.
    if lease_file is not None:
        record["lease_file"] = lease_file
    if release_file is not None:
        record.update(release_file=release_file, release_token=release_token)
    record["launcher"] = os.getpid()
    record["launcher_identity"] = branch_runtime.identity(os.getpid())
    try:
        write_runtime(path, record, exclusive=True)
    except FileExistsError:
        work.rmdir()
        raise
    process = None
    try:
        copier = PrivateCopier()
        shutil.copytree(files_object(ref), work / "data", copy_function=copier.copy_file)
        images = ROOT / "objects" / ref["object"]
        if digest(images) != ref["object"]:
            raise ValueError("checkpoint integrity verification failed")
        shutil.copytree(images, work / "images", copy_function=copier.copy_file)
        if (files_digest(work / "data", ref["files_object"]) != ref["files_object"]
                or digest(work / "images") != ref["object"]):
            raise ValueError("branch copy failed verification")
        procfd = os.open("/proc", os.O_DIRECTORY)
        try:
            with (work / "supervisor.log").open("wb") as log:
                process = subprocess.Popen(
                    ["unshare", "--mount", "--propagation", "private", "--pid", "--fork",
                     "--kill-child", "--mount-proc", "--net", "--ipc", "--", sys.executable,
                     str(Path(branch_runtime.__file__).resolve()), str(work), str(target), str(procfd),
                     *([lease_file, release_file, release_token] if release_file else [lease_file] if lease_file else [])],
                    pass_fds=(procfd,), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                    start_new_session=True)
        finally:
            os.close(procfd)
        if not select.select([process.stdout], [], [], 60)[0]:
            raise RuntimeError("branch restore timed out")
        reply = process.stdout.readline()
        if not reply:
            raise RuntimeError(f"branch restore failed; diagnostics={work}")
        init, inner = json.loads(reply)
        children = Path(f"/proc/{init}/task/{init}/children").read_text().split()
        matches = [int(child) for child in children if any(
            line.startswith("NSpid:") and int(line.split()[-1]) == inner
            for line in Path(f"/proc/{child}/status").read_text().splitlines())]
        if len(matches) != 1:
            raise RuntimeError("cannot identify restored host PID")
        pid = matches[0]
        identity = branch_runtime.identity(pid)
        caller = branch_runtime.identity(os.getpid())
        if any(identity[key] == caller[key] for key in ("pid_ns", "mount_ns")):
            raise RuntimeError("restored workload shares host namespaces")
        record.update(workload_pid=pid, identity=identity, state="starting" if release_file else "running")
        write_runtime(path, record)
        process.stdin.write(b"prepare\n" if release_file else b"resume\n")
        process.stdin.flush()
        expected_reply = b'prepared\n' if release_file else b'resumed\n'
        if not select.select([process.stdout], [], [], 5)[0] or process.stdout.readline() != expected_reply:
            raise RuntimeError("supervisor did not confirm branch resume")
        if release_file:
            record['state'] = 'prepared'
            write_runtime(path, record)
    except BaseException as exc:
        if process is not None and process.poll() is None:
            process.kill()  # unshare --kill-child tears down the private namespace.
            process.wait()
        write_runtime(path, {**record, "state": "failed", "error": str(exc)})
        raise
    finally:
        if process is not None:
            process.stdin.close()
            process.stdout.close()
    print(f"started {args.name} pid={pid}")


def branch_run(args):
    runs = ROOT / "runs"
    target = runs / f"{args.name}.json"
    if target.exists():
        raise FileExistsError(f"run metadata already exists: {args.name}")
    workspace_name = getattr(args, "workspace", None)
    binding = None
    attachment = {}
    if workspace_name is not None:
        snapshot_path(workspace_name)
        directory = ROOT / "workspaces" / workspace_name
        meta = json.loads((directory / "workspace.json").read_text())
        ref = read_ref(args.source)
        if not ref.get("files_object") or meta.get("files_object") != ref["files_object"]:
            raise ValueError("workspace does not match the snapshot's captured files")
        original = ref.get("files_source")
        if not original or meta.get("original_path") != original:
            raise ValueError("workspace does not match the original data path")
        mount_at = Path(original)
        source = directory / "data"
        if (not source.is_dir() or source.resolve() != source or
                not mount_at.is_absolute() or mount_at.resolve() != mount_at or
                not mount_at.is_dir() or mount_at == Path(mount_at.anchor) or
                mount_at == ROOT or mount_at in ROOT.parents or ROOT in mount_at.parents):
            raise ValueError("invalid workspace data directory or mount destination")
        binding = source, mount_at
        attachment = {"workspace": workspace_name, "workspace_path": str(source),
                      "workspace_target": str(mount_at)}
    branch(args)
    pid = restore(argparse.Namespace(name=args.name, sandbox=True, binding=binding))
    if pid is None:
        raise RuntimeError("sandboxed restore did not report a PID")
    try:
        identity = branch_runtime.identity(pid)
    except (FileNotFoundError, ProcessLookupError) as exc:
        raise RuntimeError("restore completed but the recorded restored PID is not alive") from exc
    runs.mkdir(parents=True, exist_ok=True)
    write_runtime(target, {
        "name": args.name, "pid": pid, "workload_pid": pid,
        "identity": identity, "state": "running",
        "restored_from": args.source, "snapshot": args.name, **attachment,
        "created_at": time.time(), "managed": True,
        "isolated": True, "isolation_mode": "criu-ns-pid-mount"
    }, exclusive=True)
    print(f"branch-run {args.name} pid={pid}")


def status(args):
    runs = ROOT / "runs"
    entries = []
    for path in sorted(runs.glob("*.json")) if runs.exists() else []:
        try:
            data = json.loads(path.read_text())
            pid = data.get("workload_pid", data.get("pid"))
            state = data.get("state")
            if state == "starting" and not branch_alive({"workload_pid": data["launcher"], "identity": data["launcher_identity"]}):
                state = "failed"
            if state in ("prepared", "running"):
                state = state if branch_alive(data) else "stopped"
            entries.append({"name": path.stem, "pid": pid,
                            "state": state or ("running" if process_alive(pid) else "stopped"),
                            "snapshot": data.get("snapshot"),
                            "workspace": data.get("workspace"),
                            "isolated": data.get("isolated"),
                            "isolation_mode": data.get("isolation_mode", "unknown")})
        except (OSError, ValueError, KeyError, TypeError) as exc:
            entries.append({"name": path.stem, "state": "invalid", "error": str(exc)})
    known = {row["name"] for row in entries}
    for ref in sorted((ROOT / "refs").glob("*")):
        if ref.name in known or not ref.is_file():
            continue
        try:
            metadata = read_ref(ref.name)
        except (ValueError, OSError):
            continue
        if metadata.get("execution_branch") == ref.name:
            entries.append({"name": ref.name, "state": "ready", "snapshot": ref.name,
                            "restored_from": metadata["branched_from"], "pid": None})
    print(json.dumps(sorted(entries, key=lambda entry: entry["name"]), indent=2))


def stop_run(args):
    _, data = run_metadata(args.name)
    pid = data.get("workload_pid")
    independent = data.get("isolation_mode") == "independent"
    if data.get("state") == "stopped" or (independent and data.get("state") not in ("prepared", "running")):
        return
    if type(pid) is not int or pid <= 1 or not data.get("identity"):
        raise ValueError("cannot safely stop this run: no verified workload PID and identity")
    if sys.platform != "linux":
        raise RuntimeError("stop requires Linux")
    if not branch_alive(data):
        print(f"{args.name} already stopped")
        return
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise RuntimeError("stop requires Linux with pidfd support")
    try:
        fd = os.pidfd_open(pid)
        try:
            if not branch_alive(data):
                print(f"{args.name} already stopped")
                return
            sig = signal.SIGKILL if independent and data.get("state") == "prepared" else signal.SIGTERM
            signal.pidfd_send_signal(fd, sig)
        finally:
            os.close(fd)
    except ProcessLookupError:
        print(f"{args.name} already stopped")
        return
    print(f"stopped {args.name} pid={pid}")


def workspace_visible(pid, source, target):
    # Resolve through the workload's root to inspect its mount namespace.
    workload_path = Path(f"/proc/{pid}/root") / target.relative_to("/")
    return os.path.samestat(source.stat(), workload_path.stat())


def attach_workspace(args):
    if sys.platform != "linux":
        raise RuntimeError("workspace attachment requires Linux")
    if shutil.which("nsenter") is None or shutil.which("mount") is None:
        raise RuntimeError("workspace attachment requires nsenter and mount")
    snapshot_path(args.run)
    snapshot_path(args.workspace)
    run_path, run_data = run_metadata(args.run)
    pid = run_data.get("workload_pid", run_data.get("pid"))
    if not process_alive(pid):
        raise RuntimeError(f"run is not alive: {args.run}")
    if run_data.get("isolation_mode") != "criu-ns-pid-mount":
        raise ValueError("workspace attachment requires a branch restored with branch-run")
    if os.readlink(f"/proc/{pid}/ns/mnt") == os.readlink("/proc/self/ns/mnt"):
        raise RuntimeError("cannot attach a workspace in the caller's mount namespace")
    workspace_dir = ROOT / "workspaces" / args.workspace
    metadata_path = workspace_dir / "workspace.json"
    data_dir = workspace_dir / "data"
    if not metadata_path.is_file() or not data_dir.is_dir():
        raise FileNotFoundError(f"workspace not found: {args.workspace}")
    workspace_data = json.loads(metadata_path.read_text())
    snapshot_name = run_data.get("snapshot")
    if not isinstance(snapshot_name, str):
        raise ValueError("run was not restored from a snapshot")
    snapshot_data = read_ref(snapshot_name)
    if not snapshot_data.get("files_object") or snapshot_data.get("files_object") != workspace_data.get("files_object"):
        raise ValueError("workspace and runtime snapshot have different filesystem objects")
    original = workspace_data.get("original_path")
    if not isinstance(original, str) or original != snapshot_data.get("files_source"):
        raise ValueError("workspace snapshot has no original application-data path")
    mount_target = Path(original)
    if not mount_target.is_absolute() or mount_target == Path("/") or not mount_target.is_dir():
        raise ValueError("workspace mount target must be an existing absolute directory other than /")
    source = data_dir.resolve()
    os.kill(pid, SIGSTOP)
    try:
        if not workspace_visible(pid, source, mount_target):
            command("nsenter", "-t", str(pid), "-m", "--", "mount", "--make-rprivate", "/")
            command("nsenter", "-t", str(pid), "-m", "--", "mount", "--bind",
                    str(source), str(mount_target))
            if not workspace_visible(pid, source, mount_target):
                raise RuntimeError(f"branch {args.run} cannot see workspace {args.workspace} at {mount_target}")
    finally:
        os.kill(pid, SIGCONT)
    run_data["workspace"] = args.workspace
    run_data["workspace_path"] = str(data_dir.resolve())
    run_data["workspace_target"] = str(mount_target)
    run_path.write_text(json.dumps(run_data, indent=2) + "\n")
    workspace_data["runtime_attached"] = True
    workspace_data["attached_run"] = args.run
    metadata_path.write_text(json.dumps(workspace_data, indent=2) + "\n")
    print(f"attached workspace {args.workspace} to {args.run} at {mount_target}")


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
    if (ROOT / "runs" / f"{args.name}.json").exists() or (snapshot_path(args.name).exists() and read_ref(args.name).get("execution_branch")):
        raise FileExistsError(f"run name already used: {args.name}")
    if not args.program:
        raise ValueError("specify a command after --")
    program = args.program[1:] if args.program[0] == "--" else args.program
    if not program:
        raise ValueError("specify a command after --")
    logs = ROOT / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    launch = program
    cgroup_path = None
    memory_max = getattr(args, "memory_max", None)
    pids_max = getattr(args, "pids_max", None)
    cpu_max = getattr(args, "cpu_max", None)
    if any((memory_max, pids_max, cpu_max)):
        if not hasattr(args, "memory_max"):
            raise RuntimeError("cgroup limits are unavailable")
        cgroup_root = Path("/sys/fs/cgroup/execsnap")
        try:
            cgroup_root.mkdir(parents=True, exist_ok=True)
            cgroup_path = cgroup_root / args.name
            cgroup_path.mkdir()
            limits = {"memory.max": memory_max, "pids.max": pids_max,
                      "cpu.max": cpu_max}
            for filename, value in limits.items():
                if value:
                    (cgroup_path / filename).write_text(str(value))
        except OSError as exc:
            raise RuntimeError(f"unable to create cgroup (run as root): {exc}") from exc
    if args.isolated:
        if shutil.which("unshare") is None:
            raise RuntimeError("isolated run requires util-linux unshare")
        # Many hardened cloud images disable unprivileged user namespaces.
        # When Execsnap is already root, use privileged namespaces directly;
        # otherwise request the user namespace mapping explicitly.
        namespace_flags = ["--mount", "--propagation", "private", "--pid", "--fork", "--mount-proc", "--net"]
        if getattr(os, "geteuid", lambda: 1)() != 0:
            namespace_flags = ["--user", "--map-root-user"] + namespace_flags
        launch = ["unshare"] + namespace_flags + ["--"] + program
    with (logs / f"{args.name}.log").open("x") as output:
        process = subprocess.Popen(launch, stdin=subprocess.DEVNULL, stdout=output,
                                   stderr=subprocess.STDOUT, start_new_session=True)
    workload_pid = process.pid
    if args.isolated:
        # unshare remains as the host-side supervisor; its first child is the
        # process living in the new PID namespace and is the CRIU target.
        children_file = Path(f"/proc/{process.pid}/task/{process.pid}/children")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                children = children_file.read_text().split()
            except OSError:
                children = []
            if children:
                workload_pid = int(children[0])
                break
            time.sleep(0.01)
    if cgroup_path is not None:
        try:
            (cgroup_path / "cgroup.procs").write_text(str(process.pid))
        except OSError as exc:
            process.terminate()
            raise RuntimeError(f"unable to attach process to cgroup: {exc}") from exc
    metadata = ROOT / "runs"
    metadata.mkdir(parents=True, exist_ok=True)
    try:
        identity = branch_runtime.identity(workload_pid)
        if args.isolated and workload_pid != process.pid and str(workload_pid) not in children_file.read_text().split():
            raise ProcessLookupError(workload_pid)
    except (FileNotFoundError, ProcessLookupError):
        identity = None  # A short-lived workload may already have exited.
    write_runtime(metadata / f"{args.name}.json", {
        "name": args.name, "pid": process.pid, "workload_pid": workload_pid,
        "identity": identity, "state": "running" if identity is not None else "stopped",
        "isolated": args.isolated, "checkpointable": getattr(args, "checkpointable", False),
        "command": program, "created_at": time.time(),
        "cgroup": str(cgroup_path) if cgroup_path else None
    }, exclusive=True)
    print(f"pid={process.pid} workload_pid={workload_pid} isolated={args.isolated} log={logs / (args.name + '.log')}")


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


def validate_snapshot_parent(name, parent):
    if parent is not None:
        if not isinstance(parent, str):
            raise ValueError(f"invalid parent in snapshot reference {name}")
        snapshot_path(parent)


def history(args):
    """Read the lineage of a named reference, newest first."""
    entries = []
    seen = set()
    name = args.name
    while name is not None:
        if name in seen:
            raise ValueError(f"cycle in snapshot history at {name}")
        seen.add(name)
        try:
            ref = read_ref(name)
        except FileNotFoundError:
            child = f" (parent of {entries[-1]['name']})" if entries else ""
            raise ValueError(f"missing snapshot reference {name}{child}") from None
        parent = ref.get("branched_from")
        validate_snapshot_parent(name, parent)
        entries.append({"name": name, "parent": parent, "object": ref["object"],
                        "files_object": ref.get("files_object")})
        name = parent
    print(json.dumps(entries, indent=2))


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


def audit_snapshot_history(parents):
    """Check each parent link once, even when many branches share ancestors."""
    checked = set()
    errors = []
    for name in parents:
        chain = set()
        while name is not None and name not in checked:
            if name in chain:
                errors.append({"reference": name, "error": f"cycle in snapshot history at {name}"})
                break
            chain.add(name)
            parent = parents[name]
            try:
                validate_snapshot_parent(name, parent)
            except ValueError as exc:
                errors.append({"reference": name, "error": str(exc)})
                break
            if parent is not None and parent not in parents:
                errors.append({"reference": name, "error": f"missing or unreadable parent reference {parent}"})
                break
            name = parent
        checked.update(chain)
    return errors


def audit_store():
    errors, references, objects = [], {}, {}
    from incremental import read_block
    blocks, block_refs = {}, set()
    for block in sorted((ROOT / "blocks").glob("*")):
        try:
            read_block(ROOT / "blocks", "blocks/" + block.name)
            blocks[block.name] = "valid"
        except (OSError, ValueError) as exc:
            blocks[block.name] = "invalid"
            errors.append({"block": block.name, "error": str(exc)})
    refs_dir, objects_dir = ROOT / "refs", ROOT / "objects"
    parents = {}
    for ref in sorted(refs_dir.iterdir()) if refs_dir.exists() else []:
        try:
            if ref.is_symlink() or not ref.is_file():
                raise ValueError("reference must be a regular file")
            data = read_ref(ref.name)
            references[ref.name] = data["object"]
            parents[ref.name] = data.get("branched_from")
        except (OSError, ValueError) as exc:
            errors.append({"reference": ref.name, "error": str(exc)})
    errors.extend(audit_snapshot_history(parents))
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
    deltas = {}
    for archive in sorted((ROOT / "deltas").glob("*.zip")):
        try:
            deltas[archive.stem] = {"status": "valid", **check_delta(archive.stem)}
            import zipfile
            with zipfile.ZipFile(archive) as delta:
                block_refs.update(member[7:] for member in json.loads(delta.read("header")).get("blocks", []))
        except (OSError, ValueError) as exc:
            deltas[archive.stem] = {"status": "invalid"}
            errors.append({"delta": archive.stem, "error": str(exc)})
    checkpoint_pins = {}
    for pin in sorted((ROOT / "checkpoint_pins").glob("*")):
        try:
            if pin.is_symlink() or not pin.is_file():
                raise ValueError("checkpoint retention pin must be a regular file")
            proof = json.loads(pin.read_text())
            if not isinstance(proof, dict) or set(proof) != {"checkpoint", "job", "fence"}:
                raise ValueError("invalid checkpoint retention pin")
            metadata = read_ref(pin.name).get("distributed_checkpoint")
            if not isinstance(metadata, dict) or any(metadata.get(key) != value for key, value in proof.items()):
                raise ValueError("checkpoint retention proof differs from its reference")
            checkpoint_pins[pin.name] = proof
        except (OSError, ValueError) as exc:
            errors.append({"checkpoint_pin": pin.name, "error": str(exc)})
    return {"ok": not errors, "checkpoint_pins": checkpoint_pins, "blocks": blocks, "unreferenced_blocks": sorted(set(blocks) - block_refs), "references": references, "objects": objects, "deltas": deltas,
            "unreferenced_objects": sorted(set(objects) - set(references.values())),
            "filesystem_objects": files, "unreferenced_filesystem_objects": sorted(set(files) - file_refs), "errors": errors}


def workspace_metadata(directory):
    path = directory / "workspace.json"
    try:
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError("expected a regular metadata file")
        meta = json.loads(path.read_text())
        if not isinstance(meta, dict) or not isinstance(meta.get("source"), str):
            raise ValueError("missing workspace source")
        snapshot_path(meta["source"])
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(f"cannot read metadata for workspace {directory.name}: {exc}") from exc
    return meta


def snapshot_dependents(name):
    """List store entries that still need this snapshot reference."""
    target = snapshot_path(name)
    dependents = []
    pin = ROOT / "checkpoint_pins" / name
    if pin.exists() or pin.is_symlink():
        if pin.is_symlink() or not pin.is_file():
            raise ValueError("unsafe distributed checkpoint retention pin")
        proof = json.loads(pin.read_text())
        if not isinstance(proof, dict) or not isinstance(proof.get("checkpoint"), str):
            raise ValueError("invalid distributed checkpoint retention pin")
        dependents.append({"kind": "checkpoint-set", "name": proof["checkpoint"]})
    runtime = ROOT / "runs" / f"{name}.json"
    if runtime.exists() and read_ref(name).get("execution_branch"):
        dependents.append({"kind": "run", "name": name})
    refs = ROOT / "refs"
    for ref in sorted(refs.iterdir()) if refs.exists() else []:
        if ref.is_file() and not ref.is_symlink() and ref.name != name:
            if read_ref(ref.name).get("branched_from") == name:
                dependents.append({"kind": "snapshot", "name": ref.name})
    workspaces = ROOT / "workspaces"
    if workspaces.resolve() != workspaces:
        raise ValueError("unsafe workspaces directory")
    for directory in sorted(workspaces.iterdir()) if workspaces.exists() else []:
        if not directory.is_symlink() and directory.is_file():
            continue
        meta = workspace_metadata(directory)
        if snapshot_path(meta["source"]) == target:
            dependents.append({"kind": "workspace", "name": directory.name})
    import zipfile
    for archive in sorted((ROOT / "deltas").glob("*.zip")):
        try:
            if archive.is_symlink() or not archive.is_file():
                raise ValueError("not a regular file")
            with zipfile.ZipFile(archive) as source:
                header = json.loads(source.read("header"))
            if header.get("parent") == name:
                dependents.append({"kind": "delta", "name": archive.stem})
        except (OSError, zipfile.BadZipFile, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot safely delete while delta archive {archive.name} is unreadable: {exc}") from exc
    return dependents


def delete_snapshot(args):
    ref = snapshot_path(args.name)
    if not ref.is_file() or ref.is_symlink():
        raise FileNotFoundError(f"snapshot does not exist: {args.name}")
    dependents = snapshot_dependents(args.name)
    plan = {"snapshot": args.name, "dependent_count": len(dependents), "dependents": dependents,
            "deleted": False}
    if dependents:
        print(json.dumps(plan, indent=2))
        raise ValueError("snapshot has dependents; see the deletion plan")
    if not getattr(args, "apply", False):
        print(json.dumps(plan, indent=2))
        return
    ref.unlink()
    plan["deleted"] = True
    print(json.dumps(plan, indent=2))


def storage_stats(args):
    """Report immutable object reuse separately from compressed delta storage."""
    audit = audit_store()
    if not audit["ok"]:
        raise ValueError("store audit failed; run fsck before measuring storage")
    def size(folder):
        return sum(path.stat().st_size for path in folder.rglob("*") if path.is_file())
    image_sizes = {key: size(ROOT / "objects" / key) for key in audit["objects"]}
    file_sizes = {key: size(ROOT / "files" / key) for key in audit["filesystem_objects"]}
    logical = 0
    for name in audit["references"]:
        ref = read_ref(name)
        logical += image_sizes[ref["object"]] + file_sizes.get(ref.get("files_object"), 0)
    stored = sum(image_sizes.values()) + sum(file_sizes.values())
    print(json.dumps({"reference_logical_bytes": logical, "unique_object_bytes": stored,
                      "shared_block_bytes": size(ROOT / "blocks"),
                      "delta_archive_bytes": sum(path.stat().st_size for path in (ROOT / "deltas").glob("*.zip")),
                      "memory_objects": len(image_sizes), "filesystem_objects": len(file_sizes),
                      "references": len(audit["references"])}, indent=2))


def garbage_collect(args):
    """Delete only valid immutable objects no live reference can reach."""
    report = audit_store()
    if not report["ok"]:
        raise RuntimeError("refusing garbage collection while fsck reports errors")
    objects = report["unreferenced_objects"]
    files = report["unreferenced_filesystem_objects"]
    plan = {"objects": objects, "filesystem_objects": files, "blocks": report["unreferenced_blocks"], "deleted": False}
    if not getattr(args, "apply", False):
        print(json.dumps(plan, indent=2))
        return
    for key in objects:
        shutil.rmtree(ROOT / "objects" / key)
    for key in files:
        shutil.rmtree(ROOT / "files" / key)
    for key in report["unreferenced_blocks"]:
        (ROOT / "blocks" / key).unlink()
    plan["deleted"] = True
    print(json.dumps(plan, indent=2))


def workspace_base(name):
    snapshot_path(name)
    directory = ROOT / "workspaces" / name
    data = directory / "data"
    if data.resolve() != data or not data.is_dir():
        raise ValueError("workspace data must be an existing real directory")
    meta = workspace_metadata(directory)
    ref = read_ref(meta["source"])
    if not ref.get("files_object") or ref["files_object"] != meta.get("files_object"):
        raise ValueError("workspace base does not match its snapshot reference")
    return data, meta["source"], ref, files_object(ref)


def workspace_commit(args):
    if snapshot_path(args.revision).exists():
        raise FileExistsError(f"revision already exists: {args.revision}")
    data, parent, ref, _ = workspace_base(args.name)
    if digest(ROOT / "objects" / ref["object"]) != ref["object"]:
        raise ValueError("base checkpoint integrity verification failed")
    expected = files_digest(data)
    key = store_files_tree(data)
    if key != expected or files_digest(data) != expected:
        raise RuntimeError("workspace changed during capture; pause writers and retry")
    publish_ref(args.revision, {**ref, "files_object": key, "branched_from": parent,
                                "workspace_source": args.name, "created_at": time.time()})
    print(f"{args.revision} files={key} memory_from={parent}")


def workspace_diff(args):
    data, parent, _, base = workspace_base(args.name)
    before = inventory(base, include_tree=True)
    after = inventory(data, include_tree=True)
    print(json.dumps({"workspace": args.name, "base": parent,
                      "added": sorted(after.keys() - before.keys()),
                      "removed": sorted(before.keys() - after.keys()),
                      "changed": sorted(k for k in before.keys() & after.keys()
                                        if before[k] != after[k])}, indent=2))


def workspace(args):
    """Materialize private application data; does not remap a restored process."""
    snapshot_path(args.name)  # Validate before using the name as a path.
    data = read_ref(args.source)
    folder = files_object(data)
    if folder is None:
        raise ValueError("snapshot has no captured files; checkpoint with --files first")
    parent = ROOT / "workspaces"
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / args.name
    # Reserve the name exclusively. Never overwrite another workspace.
    target.mkdir()
    try:
        copier = PrivateCopier()
        shutil.copytree(folder, target / "data", copy_function=copier.copy_file)
        storage = "full-copy"
        if copier.reflinked:
            storage = "mixed" if copier.copied else "reflink"
        (target / "workspace.json").write_text(json.dumps({
            "name": args.name, "source": args.source,
            "files_object": data["files_object"],
            "original_path": data.get("files_source"),
            "created_at": time.time(), "storage": storage, **copier.counts(),
            "runtime_attached": False
        }, indent=2) + "\n")
    except Exception:
        # Only this invocation's newly reserved directory is removed.
        shutil.rmtree(target)
        raise
    print(f"workspace {args.name}: {target / 'data'} (not attached to a runtime)")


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
    import distributed_runtime
    p = sub.add_parser("group-capture", help="internal frozen checkpoint participant capture")
    p.add_argument("journal")
    p.set_defaults(fn=lambda args: distributed_runtime.capture(sys.modules[__name__], args.journal))
    import cluster_cli
    cluster_cli.register(sub, sys.modules[__name__])
    import kubernetes_manifests
    kubernetes_manifests.register(sub)
    import migration_cli
    migration_cli.register(sub, sys.modules[__name__])
    import container_runtime
    container_runtime.register(sub, sys.modules[__name__])
    p = sub.add_parser("checkpoint"); p.add_argument("pid", type=int); p.add_argument("name"); files = p.add_mutually_exclusive_group(); files.add_argument("--files", help="directory to capture separately"); files.add_argument("--branch-files", help="copy application data during the frozen post-dump hook"); p.add_argument("--parent", help="store a verified delta against this snapshot, with --branch-files"); p.add_argument("--pre-dump-rounds", type=int, default=0); p.set_defaults(fn=checkpoint)
    p = sub.add_parser("migration-capture")
    p.add_argument("pid", type=int)
    p.add_argument("name")
    p.add_argument("--files", dest="branch_files", required=True)
    p.add_argument("--stop-source", required=True, action="store_true")
    p.add_argument("--pre-dump-rounds", type=int, default=0)
    p.set_defaults(fn=lambda args: migration_cli.capture(args, sys.modules[__name__]), migration=True)
    p = sub.add_parser("checkpoint-tree")
    p.add_argument("pid", type=int)
    p.add_argument("name")
    p.add_argument("--branch-files")
    p.add_argument("--parent")
    p.add_argument("--pre-dump-rounds", type=int, default=0)
    p.set_defaults(fn=checkpoint, tree=True)
    p = sub.add_parser("checkpoint-run"); p.add_argument("run"); p.add_argument("name"); p.add_argument("--files", help="directory to capture separately"); p.set_defaults(fn=checkpoint_run)
    p = sub.add_parser("checkpoint-branch"); p.add_argument("run"); p.add_argument("name"); p.add_argument("--incremental", action="store_true"); p.set_defaults(fn=checkpoint_branch)
    p = sub.add_parser("expand-checkpoint"); p.add_argument("delta"); p.add_argument("name"); p.set_defaults(fn=expand_checkpoint)
    p = sub.add_parser("verify-delta", help="reconstruct and verify one incremental archive"); p.add_argument("delta"); p.set_defaults(fn=verify_delta)
    p = sub.add_parser("repack-delta", help="write a verified packed copy under a new name")
    p.add_argument("delta"); p.add_argument("name"); p.add_argument("--shared-blocks", action="store_true"); p.set_defaults(fn=repack_delta)
    p = sub.add_parser("benchmark-delta", help="time verified reconstruction on the store filesystem")
    p.add_argument("delta"); p.add_argument("--runs", type=int, default=3)
    p.add_argument("--compare", metavar="DELTA", help="alternate with another encoding of the same revision")
    p.set_defaults(fn=benchmark_delta)
    p = sub.add_parser("restore-delta", help="restore a delta with a private copy of its captured files")
    p.add_argument("delta"); p.add_argument("--trace", action="store_true",
        help="save paired restore timings in the operation directory"); p.set_defaults(fn=restore_delta)
    p = sub.add_parser("restore"); p.add_argument("name"); p.add_argument("--sandbox", action="store_true", help="restore into a new PID and mount namespace"); p.set_defaults(fn=restore)
    p = sub.add_parser("fork"); p.add_argument("source"); p.add_argument("name"); p.set_defaults(fn=fork_execution)
    p = sub.add_parser("start"); p.add_argument("name"); p.set_defaults(fn=start_execution)
    p = sub.add_parser("branch"); p.add_argument("source"); p.add_argument("name"); p.set_defaults(fn=branch)
    p = sub.add_parser("branch-run"); p.add_argument("source"); p.add_argument("name"); p.add_argument("--workspace", help="mount a prepared workspace before restore"); p.set_defaults(fn=branch_run)
    p = sub.add_parser("diff"); p.add_argument("left"); p.add_argument("right"); p.set_defaults(fn=diff)
    p = sub.add_parser("run"); p.add_argument("name"); mode = p.add_mutually_exclusive_group(); mode.add_argument("--isolated", action="store_true"); mode.add_argument("--checkpointable", action="store_true"); p.add_argument("--memory-max"); p.add_argument("--pids-max"); p.add_argument("--cpu-max"); p.add_argument("program", nargs=argparse.REMAINDER); p.set_defaults(fn=run)
    p = sub.add_parser("list"); p.set_defaults(fn=list_refs)
    p = sub.add_parser("status"); p.set_defaults(fn=status)
    p = sub.add_parser("stop"); p.add_argument("name"); p.set_defaults(fn=stop_run)
    p = sub.add_parser("verify"); p.add_argument("name"); p.set_defaults(fn=verify)
    p = sub.add_parser("doctor"); p.set_defaults(fn=doctor)
    p = sub.add_parser("inspect"); p.add_argument("name"); p.set_defaults(fn=inspect_snapshot)
    p = sub.add_parser("history", help="show snapshot ancestry, newest first"); p.add_argument("name"); p.set_defaults(fn=history)
    p = sub.add_parser("storage-stats"); p.set_defaults(fn=storage_stats)
    p = sub.add_parser("fsck"); p.set_defaults(fn=fsck)
    p = sub.add_parser("delete-snapshot", help="remove an unreferenced snapshot name; dry run by default")
    p.add_argument("name"); p.add_argument("--apply", action="store_true"); p.set_defaults(fn=delete_snapshot)
    p = sub.add_parser("gc", help="remove valid unreferenced immutable objects; dry run by default")
    p.add_argument("--apply", action="store_true"); p.set_defaults(fn=garbage_collect)
    p = sub.add_parser("checkout"); p.add_argument("name"); p.add_argument("destination"); p.set_defaults(fn=checkout)
    p = sub.add_parser("workspace"); p.add_argument("source"); p.add_argument("name"); p.set_defaults(fn=workspace)
    p = sub.add_parser("workspace-diff"); p.add_argument("name"); p.set_defaults(fn=workspace_diff)
    p = sub.add_parser("workspace-commit"); p.add_argument("name"); p.add_argument("revision"); p.set_defaults(fn=workspace_commit)
    p = sub.add_parser("attach-workspace"); p.add_argument("run"); p.add_argument("workspace"); p.set_defaults(fn=attach_workspace)
    args = parser.parse_args()
    try:
        from store_lock import locked
        with locked(ROOT):
            args.fn(args)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"error: {exc}\n")


if __name__ == "__main__":
    main()
