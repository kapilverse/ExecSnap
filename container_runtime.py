"""Single-host Docker/CRIU snapshots of managed containers.

The Docker daemon owns process-tree and namespace capture. External mounts,
networking, terminals and externally managed containers are rejected.
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import re
import tempfile
import time

HOST = os.environ.get("EXECSNAP_DOCKER_HOST", "unix:///var/run/docker.sock")
LABEL = "org.execsnap.managed"


def docker(*args):
    if not HOST.startswith("unix:///") or "\0" in HOST:
        raise ValueError("container snapshots require a local Unix Docker socket")
    try:
        result = subprocess.run(["docker", "--host", HOST, *map(str, args)],
                                check=True, capture_output=True, text=True, timeout=180)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"Docker {args[0]} failed: {exc.stderr.strip()}") from exc
    return result.stdout.strip()


def daemon():
    if sys.platform != "linux":
        raise RuntimeError("container snapshots require a local Linux Docker Engine")
    info = json.loads(docker("info", "--format", "{{json .}}"))
    if info.get("OSType") != "linux" or not info.get("ExperimentalBuild"):
        raise ValueError("Docker Engine must be Linux with experimental checkpoint support")
    if "docker desktop" in info.get("OperatingSystem", "").lower():
        raise ValueError("Docker Desktop checkpoint support is outside the supported host profile")
    if any("rootless" in option for option in info.get("SecurityOptions", [])):
        raise ValueError("rootless Docker is unsupported")
    return {"id": info["ID"], "version": info["ServerVersion"]}


@contextmanager
def locked(engine):
    import fcntl
    engine.ROOT.mkdir(parents=True, exist_ok=True)
    with (engine.ROOT / "containers.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def inspect(container):
    records = json.loads(docker("inspect", "--type", "container", container))
    if len(records) != 1:
        raise ValueError("expected one container")
    return records[0]


def validate(record):
    config, host = record["Config"], record["HostConfig"]
    if config.get("Labels", {}).get(LABEL) != "1":
        raise ValueError("container must be created with container-run")
    if record.get("Mounts") or config.get("Volumes"):
        raise ValueError("container volumes and external mounts are unsupported")
    if config.get("Tty") or config.get("OpenStdin") or host.get("Privileged") or host.get("AutoRemove"):
        raise ValueError("terminals, interactive stdin, privileged and auto-remove containers are unsupported")
    if (host.get("NetworkMode") != "none" or host.get("PidMode", "") != ""
            or host.get("IpcMode") != "private" or host.get("UTSMode", "") != ""
            or host.get("UsernsMode", "") not in ("", "private")):
        raise ValueError("container must have private namespaces and no networking")
    for key in ("Binds", "Tmpfs", "Devices", "DeviceRequests", "VolumesFrom", "Links",
                "PortBindings", "CapAdd", "CapDrop"):
        if host.get(key):
            raise ValueError(f"unsupported container setting: {key}")
    if host.get("RestartPolicy", {}).get("Name") not in ("", "no"):
        raise ValueError("automatic restart is unsupported")
    return record["Id"]


def host_configuration(config):
    result = dict(config)
    # Docker serializes an unset OOM toggle as null before start and false after start.
    result["OomKillDisable"] = bool(result.get("OomKillDisable"))
    return result


def create(image, name, program=(), snapshot=None):
    lineage = ["--label", "org.execsnap.restored-from=" + snapshot] if snapshot else []
    return docker("create", "--name", name, "--label", LABEL + "=1",
                  "--hostname", "execsnap", "--network", "none", "--ipc", "private",
                  "--security-opt", "seccomp=unconfined", *lineage, image, *program)


def run(args, engine):
    engine.snapshot_path(args.name)
    daemon()
    with locked(engine):
        image = json.loads(docker("image", "inspect", args.image))[0]
        if image["Config"].get("Volumes"):
            raise ValueError("images declaring volumes are unsupported")
        program = args.program[1:] if args.program[:1] == ["--"] else args.program
        container = create(args.image, args.name, program)
        # A failed start leaves the created container available for inspection.
        validate(inspect(container))
        docker("start", container)
    print(container)


def checkpoint(args, engine):
    engine.snapshot_path(args.name)
    host = daemon()
    with locked(engine):
        if engine.snapshot_path(args.name).exists():
            raise FileExistsError("snapshot already exists")
        source = inspect(args.container)
        container = validate(source)
        if not source["State"].get("Running") or source["State"].get("Paused"):
            raise ValueError("container must be running and unpaused")
        work = engine.work_directory("container-dump-")
        # Record recovery information before the source is stopped by Docker.
        operation = {"container": container, "state": "capturing", "created_at": time.time()}
        engine.write_runtime(work / "operation.json", operation)
        try:
            docker("checkpoint", "create", "--checkpoint-dir", work, container, "checkpoint")
            if inspect(container)["State"].get("Running"):
                raise RuntimeError("Docker failed to stop the checkpointed container")
            images = work / "checkpoint"
            if not (images / "inventory.img").is_file() or not (images / "inventory.img").stat().st_size:
                raise ValueError("Docker produced no checkpoint inventory")
            image_id = docker("commit", container)
            files = work / "files"
            files.mkdir()
            docker("image", "save", "--output", files / "image.tar", image_id)
            image_meta = json.loads(docker("image", "inspect", image_id))[0]
            key = engine.digest(images)
            target = engine.ROOT / "objects" / key
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if engine.digest(target) != key:
                    raise ValueError("existing container checkpoint is corrupt")
            else:
                staged = work / "publish"
                shutil.copytree(images, staged)
                engine.publish_object(staged, target)
            ref = {"backend": "docker", "object": key,
                   "files_object": engine.store_files_tree(files),
                   "container": container, "image": image_id, "daemon": host,
                   "config": image_meta["Config"], "host_config": source["HostConfig"],
                   "created_at": time.time()}
            parent = source["Config"].get("Labels", {}).get("org.execsnap.restored-from")
            if parent:
                if engine.read_ref(parent).get("backend") != "docker":
                    raise ValueError("container parent must be a Docker snapshot")
                ref["branched_from"] = parent
            engine.publish_ref(args.name, ref)
            engine.write_runtime(work / "operation.json", {**operation, "state": "captured",
                                                         "snapshot": args.name, "image": image_id})
        except BaseException as exc:
            engine.write_runtime(work / "operation.json", {**operation, "state": "failed", "error": str(exc)})
            raise
    print(f"captured {args.name}; source stopped; diagnostics={work}")


def install_checkpoint(container, work, engine):
    info = json.loads(docker("info", "--format", "{{json .}}"))
    root = Path(info["DockerRootDir"])
    if not root.is_absolute() or not re.fullmatch("[0-9a-f]{64}", container):
        raise ValueError("invalid local Docker checkpoint destination")
    directory = root / "containers" / container
    if not directory.is_dir() or directory.resolve() != directory:
        raise ValueError("Docker container directory must be local and canonical")
    parent = directory / "checkpoints"
    parent.mkdir(exist_ok=True)
    if parent.resolve() != parent:
        raise ValueError("unsafe Docker checkpoint directory")
    with tempfile.TemporaryDirectory(dir=parent, prefix=".execsnap-") as staging:
        staged = Path(staging) / "checkpoint"
        shutil.copytree(work / "checkpoint", staged)
        if engine.digest(staged) != engine.digest(work / "checkpoint"):
            raise ValueError("Docker checkpoint copy failed verification")
        engine.publish_object(staged, parent / "checkpoint")


def restore(args, engine):
    engine.snapshot_path(args.name)
    ref = engine.read_ref(args.snapshot)
    if ref.get("backend") != "docker":
        raise ValueError("container-restore requires a Docker checkpoint")
    if daemon() != ref["daemon"]:
        raise ValueError("container restore requires the original Docker daemon and version")
    with locked(engine):
        images = engine.ROOT / "objects" / ref["object"]
        if engine.digest(images) != ref["object"]:
            raise ValueError("container checkpoint integrity failure")
        files = engine.files_object(ref)
        work = engine.work_directory("container-restore-")
        # Docker may modify checkpoint images. Always restore from private copies.
        shutil.copytree(images, work / "checkpoint")
        shutil.copytree(files, work / "files")
        if (engine.digest(work / "checkpoint") != ref["object"]
                or engine.files_digest(work / "files", ref["files_object"]) != ref["files_object"]):
            raise ValueError("container restore copy integrity failure")
        docker("image", "load", "--input", work / "files/image.tar")
        image = json.loads(docker("image", "inspect", ref["image"]))[0]
        if image["Config"] != ref["config"] or image["Config"].get("Volumes"):
            raise ValueError("container image configuration mismatch")
        container = create(ref["image"], args.name, snapshot=args.snapshot)
        operation = {"container": container, "snapshot": args.snapshot, "state": "starting",
                     "created_at": time.time()}
        engine.write_runtime(work / "operation.json", operation)
        try:
            restored_config = inspect(container)
            validate(restored_config)
            if host_configuration(restored_config["HostConfig"]) != host_configuration(ref["host_config"]):
                raise ValueError("restored container host configuration differs from checkpoint")
            install_checkpoint(container, work, engine)
            docker("start", "--checkpoint", "checkpoint", container)
            if not inspect(container)["State"].get("Running"):
                raise RuntimeError("restored container is not running")
            engine.write_runtime(work / "operation.json", {**operation, "state": "running"})
        except BaseException as exc:
            # Preserve the stopped container and logs for recovery.
            if inspect(container)["State"].get("Running"):
                docker("kill", container)
            engine.write_runtime(work / "operation.json", {**operation, "state": "failed", "error": str(exc)})
            raise
    print(f"restored {args.name}; container={container}; diagnostics={work}")


def status(args, engine):
    daemon()
    record = inspect(args.container)
    validate(record)
    print(json.dumps({"container": record["Id"], "state": record["State"]}, indent=2))


def stop(args, engine):
    daemon()
    with locked(engine):
        record = inspect(args.container)
        container = validate(record)
        if record["State"].get("Running"):
            docker("stop", container)
    print(f"stopped {container}")


def register(sub, engine):
    commands = {"container-run": run, "container-checkpoint": checkpoint,
                "container-restore": restore, "container-status": status, "container-stop": stop}
    for name, function in commands.items():
        parser = sub.add_parser(name)
        if name == "container-run":
            parser.add_argument("name")
            parser.add_argument("image")
            parser.add_argument("program", nargs=argparse.REMAINDER)
        elif name == "container-checkpoint":
            parser.add_argument("container")
            parser.add_argument("name")
        elif name == "container-restore":
            parser.add_argument("snapshot")
            parser.add_argument("name")
        else:
            parser.add_argument("container")
        parser.set_defaults(fn=lambda args, fn=function: fn(args, engine))
