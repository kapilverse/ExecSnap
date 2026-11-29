"""Serialize normal CLI, service and backup operations against one store."""
from contextlib import contextmanager
import os
from pathlib import Path
import threading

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
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            _HELD.paths = held | {path}
            try:
                yield
            finally:
                _HELD.paths = held
                if os.name != "posix":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
