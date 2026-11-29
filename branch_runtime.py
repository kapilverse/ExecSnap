"""Linux supervisor for a single, stopped CRIU workload in a fresh PID namespace."""
import json
import math
import threading
import tempfile
import time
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
    return {
        "start_ticks": int(fields[19]),
        "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "pid_ns": os.readlink(proc / "ns/pid"),
        "mount_ns": os.readlink(proc / "ns/mnt"),
    }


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
        if perms[3:] == b"s" and (
            perms[1:2] == b"w"
            or len(line.split(None, 5)) < 6
            or not line.split(None, 5)[5].startswith(b"/")
        ):
            raise ValueError("writable or anonymous shared mappings are unsupported")


def check_lease(path):
    lease = json.loads(Path(path).read_text())
    if not isinstance(lease, dict):
        raise ValueError("invalid ownership lease")
    deadline = lease.get("deadline")
    if (
        type(deadline) not in (int, float)
        or not math.isfinite(deadline)
        or deadline <= time.monotonic()
        or lease.get("boot") != Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    ):
        raise RuntimeError("execution ownership lease expired")


def write_outcome(work, value):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=work, delete=False) as output:
            temporary = Path(output.name)
            json.dump(value, output)
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(temporary, work / "outcome.json")
        except FileExistsError:
            pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def watch_lease(path, work):
    while True:
        try:
            check_lease(path)
        except (OSError, ValueError, RuntimeError, AttributeError):
            try:
                print(
                    "execution ownership lease expired; tearing down namespace",
                    file=sys.stderr,
                    flush=True,
                )
                write_outcome(work, {"reason": "lease_expired", "exit_code": 70})
            finally:
                os._exit(70)
        time.sleep(.2)


def enable_loopback():
    import fcntl
    import socket
    import struct

    # Linux struct ifreq. Preserve existing interface flags and add IFF_UP.
    request = bytearray(40)
    request[:2] = b"lo"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
        fcntl.ioctl(control.fileno(), 0x8913, request, True)  # SIOCGIFFLAGS
        flags = struct.unpack_from("H", request, 16)[0]
        struct.pack_into("H", request, 16, flags | 1)
        fcntl.ioctl(control.fileno(), 0x8914, request)  # SIOCSIFFLAGS


def await_release(path, token, lease_file):
    if lease_file is None:
        raise ValueError("paused group restore requires an ownership lease")
    while True:
        check_lease(lease_file)
        try:
            value = json.loads(Path(path).read_text())
        except FileNotFoundError:
            time.sleep(.05)
            continue
        if value != {"token": token}:
            raise ValueError("group release token does not match this execution generation")
        return


def supervise(work, target, host_proc, lease_file=None, release_file=None, release_token=None):
    if os.getpid() != 1:
        raise RuntimeError("private PID namespace required")
    host_init = os.readlink("self", dir_fd=host_proc)
    os.close(host_proc)
    if lease_file is not None:
        check_lease(lease_file)
        threading.Thread(target=watch_lease, args=(lease_file, work), daemon=True).start()
    enable_loopback()
    data = work / "data"
    subprocess.run(["mount", "--bind", str(data), str(target)], check=True)
    with (work / "restore.log").open("wb") as log:
        subprocess.run(
            [
                "criu", "restore",
                "-D", str(work / "images"),
                "-W", str(work),
                "--restore-detached",
                "--leave-stopped",
                "--pidfile", str(work / "inner.pid"),
            ],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
        )
    pid = int((work / "inner.pid").read_text())
    if {int(p.name) for p in Path("/proc").iterdir() if p.name.isdecimal()} != {1, pid}:
        raise ValueError("unexpected processes in restored namespace")
    validate_task(pid, data, target)
    print(json.dumps([int(host_init), pid]), flush=True)

    # If the launcher disappears before persisting the identity, PID 1 exits.
    # Linux then tears down all tasks in this PID namespace.
    expected = b"prepare\n" if release_file is not None else b"resume\n"
    if sys.stdin.buffer.readline() != expected:
        return

    if release_file is not None:
        print("prepared", flush=True)
        try:
            await_release(release_file, release_token, lease_file)
        except (OSError, ValueError, RuntimeError, AttributeError) as exc:
            write_outcome(work, {
                "reason": "release_wait_failed",
                "exit_code": 70,
                "error": str(exc),
            })
            return

    os.kill(pid, signal.SIGCONT)
    if release_file is None:
        print("resumed", flush=True)
    _, status = os.waitpid(pid, 0)
    write_outcome(work, {
        "reason": "exited",
        "exit_code": os.waitstatus_to_exitcode(status),
    })


if __name__ == "__main__":
    supervise(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]), *sys.argv[4:])