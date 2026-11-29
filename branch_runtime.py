"""Linux supervisor for a single, stopped CRIU workload in a fresh PID namespace."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys


def identity(pid):
    proc = Path("/proc") / str(pid)
    fields = (proc / "stat").read_bytes().rsplit(b")", 1)[1].split()
    if fields[0] in (b"Z", b"X"):
        raise ProcessLookupError(pid)
    return {"start_ticks": int(fields[19]), "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "pid_ns": os.readlink(proc / "ns/pid"), "mount_ns": os.readlink(proc / "ns/mnt")}


def validate_task(pid, data, target):
    proc = Path("/proc") / str(pid)
    if pid <= 1 or (proc / "stat").read_bytes().rsplit(b")", 1)[1].split()[0] != b"T":
        raise ValueError("restore must produce a stopped workload")
    if len(list((proc / "task").iterdir())) != 1 or (proc / f"task/{pid}/children").read_text().strip():
        raise ValueError("only single-process, single-thread branches are supported")
    for kind in ("pid", "mnt", "ipc", "net"):
        if not (proc / "ns" / kind).samefile(Path("/proc/self/ns") / kind):
            raise ValueError(f"unexpected workload {kind} namespace")
    if not (proc / "root" / target.relative_to("/")).samefile(data):
        raise ValueError("restored workload cannot see the private workspace")
    for fd in (proc / "fd").iterdir():
        if fd.samefile("/dev/null"):
            continue
        path = Path(os.readlink(fd))
        if not path.is_relative_to(target) or not fd.is_file() or not fd.samefile(data / path.relative_to(target)):
            raise ValueError(f"unsupported restored file descriptor {fd.name}")
    for line in (proc / "maps").read_bytes().splitlines():
        perms = line.split()[1]
        if perms[3:] == b"s" and (perms[1:2] == b"w" or len(line.split(None, 5)) < 6
                                  or not line.split(None, 5)[5].startswith(b"/")):
            raise ValueError("writable or anonymous shared mappings are unsupported")


def supervise(work, target, host_proc):
    if os.getpid() != 1:
        raise RuntimeError("private PID namespace required")
    host_init = os.readlink("self", dir_fd=host_proc)
    os.close(host_proc)
    data = work / "data"
    subprocess.run(["mount", "--bind", str(data), str(target)], check=True)
    with (work / "restore.log").open("wb") as log:
        subprocess.run(["criu", "restore", "-D", str(work / "images"), "-W", str(work),
                        "--restore-detached", "--leave-stopped", "--pidfile", str(work / "inner.pid")],
                       check=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    pid = int((work / "inner.pid").read_text())
    if {int(p.name) for p in Path("/proc").iterdir() if p.name.isdecimal()} != {1, pid}:
        raise ValueError("unexpected processes in restored namespace")
    validate_task(pid, data, target)
    print(json.dumps([int(host_init), pid]), flush=True)
    # If the launcher disappears before persisting the identity, PID 1 exits.
    # Linux then tears down all tasks in this PID namespace.
    if sys.stdin.buffer.readline() != b"resume\n":
        return
    os.kill(pid, signal.SIGCONT)
    print("resumed", flush=True)
    os.waitpid(pid, 0)


if __name__ == "__main__":
    supervise(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]))
