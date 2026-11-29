"""Serialize normal CLI, service and backup operations against one store."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import threading
import time

_THREADS = threading.RLock()
_HELD = threading.local()


@contextmanager
def locked(store):
    path = Path(store).resolve()
    with _THREADS:
        held = getattr(_HELD, "paths", set())
        if path in held:
            yield
            return
        path.mkdir(parents=True, exist_ok=True)
        with (path / "operations.lock").open("a+b") as handle:
            if os.name == "posix":
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            else:
                import msvcrt
                handle.seek(0, os.SEEK_END)
                if not handle.tell():
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                # LK_LOCK gives up after ten attempts. Match flock's blocking
                # semantics even when another operation takes longer.
                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                            raise
                        time.sleep(0.02)
            _HELD.paths = held | {path}
            try:
                yield
            finally:
                _HELD.paths = held
                if os.name != "posix":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
