"""Capture a conservative workload/host profile for trusted offline migration."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import stat
import subprocess
import sys


VERSION = 1
MAX_FILES = 1024
MAX_HASH_BYTES = 4 * 1024**3


def _cpu_models():
    models = set()
    for processor in Path("/proc/cpuinfo").read_text().strip().split("\n\n"):
        fields = dict(line.split(":", 1) for line in processor.splitlines() if ":" in line)
        fields = {name.strip(): value.strip() for name, value in fields.items()}
        try:
            model = tuple(fields[key] for key in ("vendor_id", "cpu family", "model", "stepping"))
            flags = tuple(sorted(set(fields["flags"].split())))
        except KeyError as exc:
            raise ValueError("incomplete x86 CPU information") from exc
        if not flags:
            raise ValueError("empty CPU feature set")
        models.add((*model, flags))
    return [{"vendor": vendor, "family": family, "model": model, "stepping": stepping,
             "flags": list(flags)} for vendor, family, model, stepping, flags in sorted(models)]


def _host():
    if sys.platform != "linux" or platform.machine() != "x86_64":
        raise ValueError("migration requires x86-64 Linux")
    version = subprocess.run(["criu", "--version"], capture_output=True, text=True,
                             check=True, timeout=10).stdout.strip()
    if not re.search(r"(?m)^Version:\s*\S+", version):
        raise ValueError("unrecognized criu --version output")
    return {"arch": platform.machine(), "kernel": platform.release(), "byte_order": sys.byteorder,
            "page_size": os.sysconf("SC_PAGE_SIZE"), "cpu": _cpu_models(), "criu": version}


def _absolute(value):
    if not isinstance(value, str) or not value or len(os.fsencode(value)) >= 4096 or "\0" in value:
        raise ValueError("invalid migration path")
    path = PurePosixPath(value)
    if path.root != "/" or str(path) != value or ".." in path.parts or value.endswith(" (deleted)"):
        raise ValueError("migration paths must be absolute, normalized and available")
    return value


def _file_hash(path, budget, expected=None):
    path = Path(_absolute(path))
    resolved = path.resolve(strict=True)
    if any(resolved.is_relative_to(root) for root in ("/dev", "/sys", "/proc")):
        raise ValueError(f"virtual filesystem dependency is unsupported: {path}")
    fd = os.open(resolved, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as reader:
        before = os.fstat(reader.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"expected regular migration dependency: {path}")
        if expected is not None and (before.st_dev, before.st_ino) != expected:
            raise ValueError(f"mapped file was replaced: {path}")
        if before.st_size > budget:
            raise ValueError("migration dependencies exceed the hash byte limit")
        digest = hashlib.sha256()
        remaining = before.st_size
        while remaining:
            chunk = reader.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise ValueError(f"migration dependency changed: {path}")
            remaining -= len(chunk)
            digest.update(chunk)
        after = os.fstat(reader.fileno())
        if (before.st_size, before.st_ctime_ns) != (after.st_size, after.st_ctime_ns):
            raise ValueError(f"migration dependency changed: {path}")
        return {"size": before.st_size, "sha256": digest.hexdigest()}


def _check_workload(proc, pid):
    if list((proc / "task").iterdir()) != [proc / "task" / str(pid)]:
        raise ValueError("migration requires a single-thread process")
    if (proc / f"task/{pid}/children").read_text().strip():
        raise ValueError("migration requires a process with no children")
    if not (proc / "root").samefile("/"):
        raise ValueError("migration requires the host filesystem root")
    for kind in ("user", "mnt", "pid", "net", "ipc", "uts", "cgroup", "time"):
        caller = Path("/proc/self/ns") / kind
        if caller.exists() and not (proc / "ns" / kind).samefile(caller):
            raise ValueError(f"migration rejects a different {kind} namespace")
    for fd in (proc / "fd").iterdir():
        if not fd.samefile("/dev/null"):
            raise ValueError(f"migration rejects external file descriptor {fd.name}")


def _dependencies(proc):
    executable = _absolute(os.readlink(proc / "exe"))
    info = (proc / "exe").stat()
    inodes = {executable: (info.st_dev, info.st_ino)}
    for line in (proc / "maps").read_bytes().splitlines():
        fields = line.split(None, 5)
        mode, device, inode = fields[1:5:2] + [int(fields[4])]
        if inode == 0:
            if mode.endswith(b"s"):
                raise ValueError("migration rejects anonymous shared mappings")
            continue
        if mode.endswith(b"s") and mode[1:2] == b"w":
            raise ValueError("migration rejects writable shared mappings")
        if len(fields) != 6:
            raise ValueError("migration requires a path for file-backed mappings")
        name = _absolute(os.fsdecode(fields[5]))
        major, minor = (int(part, 16) for part in device.split(b":"))
        identity = (os.makedev(major, minor), inode)
        if inodes.setdefault(name, identity) != identity:
            raise ValueError(f"multiple mapped files at {name}")
        if len(inodes) > MAX_FILES:
            raise ValueError("too many mapped migration dependencies")
    files = {}
    remaining = MAX_HASH_BYTES
    for name, identity in sorted(inodes.items()):
        files[name] = _file_hash(name, remaining, identity)
        remaining -= files[name]["size"]
    return executable, files


def capture_profile(pid):
    """Call during the frozen post-dump action so the profile matches CRIU's tasks."""
    if type(pid) is not int or pid <= 1:
        raise ValueError("migration requires a workload PID greater than one")
    host = _host()
    proc = Path("/proc") / str(pid)
    _check_workload(proc, pid)
    cwd = _absolute(os.readlink(proc / "cwd"))
    executable, dependencies = _dependencies(proc)
    return {"version": VERSION, "host": host, "cwd": cwd, "executable": executable,
            "files": dependencies}


def capture_group_profile(record):
    """Profile an already-frozen isolated participant using its host PID.

    Mapped dependencies must still match host paths/inodes. Private mapped data
    that cannot pass that check is rejected rather than assigned a host profile.
    """
    from distributed_runtime import validate_frozen
    validate_frozen(record)
    proc = Path('/proc') / str(record['workload_pid'])
    if not (proc / 'root').samefile('/'):
        raise ValueError('group recovery requires the host filesystem root')
    host = _host()
    cwd = _absolute(os.readlink(proc / 'cwd'))
    executable, dependencies = _dependencies(proc)
    validate_frozen(record)
    return dict(version=VERSION, host=host, cwd=cwd, executable=executable, files=dependencies)


def validate_profile(profile):
    """Raise if the destination fails the profile. CRIU still validates its restore."""
    if not isinstance(profile, dict) or type(profile.get("version")) is not int or profile["version"] != VERSION:
        raise ValueError("missing or unsupported migration profile")
    local = _host()
    source = profile.get("host")
    if not isinstance(source, dict) or source.keys() != local.keys():
        raise ValueError("invalid migration host profile")
    for key, value in local.items():
        if source[key] != value:
            raise ValueError(f"incompatible migration host: {key}")
    cwd = Path(_absolute(profile.get("cwd")))
    if not cwd.is_dir():
        raise ValueError(f"missing workload current directory: {cwd}")
    executable = _absolute(profile.get("executable"))
    files = profile.get("files")
    if not isinstance(files, dict) or executable not in files or len(files) > MAX_FILES:
        raise ValueError("invalid migration file dependencies")
    remaining = MAX_HASH_BYTES
    for name, expected in files.items():
        if (not isinstance(expected, dict) or type(expected.get("size")) is not int
                or not 0 <= expected["size"] <= remaining or not isinstance(expected.get("sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", expected["sha256"])):
            raise ValueError("invalid migration dependency metadata")
        if _file_hash(name, remaining) != expected:
            raise ValueError(f"migration dependency mismatch: {name}")
        remaining -= expected["size"]


if __name__ == "__main__":
    profile = capture_profile(int(sys.argv[1]))
    with Path(sys.argv[2]).open("x", encoding="utf-8") as output:
        json.dump(profile, output, sort_keys=True)
