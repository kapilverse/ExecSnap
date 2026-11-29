"""Exercise a loopback listener and an established connection with the default CLI."""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile

from linux_open_file_smoke import PROJECT, wait_for


def worker(root):
    token = secrets.token_hex(16)
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(45)
        (root / "ready.json").write_text(json.dumps([listener.getsockname()[1], token]))
        connection, _ = listener.accept()
        with connection:
            connection.settimeout(30)
            connection.sendall(bytes.fromhex(token))
            if connection.recv(1) == b"?":
                connection.sendall(b"!")


def main():
    if sys.platform != "linux" or os.geteuid() != 0:
        raise SystemExit("Run as root on Linux with CRIU installed")
    root = Path(tempfile.mkdtemp(prefix="execsnap-tcp-"))
    store = root / "store"
    print(f"Test artifacts: {root}", flush=True)

    def cli(*args, check=True):
        return subprocess.run([sys.executable, str(PROJECT / "execsnap.py"), *args],
                              env=dict(os.environ, EXECSNAP_STORE=str(store)),
                              timeout=60, check=check)

    cli("doctor")
    process = subprocess.Popen([sys.executable, __file__, "--worker", str(root)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        port, token = wait_for(root / "ready.json")
        cli("checkpoint", str(process.pid), "listener")
        with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
            with client.makefile("rb") as stream:
                if stream.read(16).hex() != token:
                    raise RuntimeError("original worker returned an unexpected token")
                result = cli("checkpoint", str(process.pid), "connected", check=False)
                if result.returncode == 0 or (store / "refs/connected").exists():
                    raise RuntimeError("expected default checkpoint to reject established TCP")
                client.sendall(b"?")
                if stream.read(1) != b"!":
                    raise RuntimeError("connection stopped working after checkpoint rejection")
        if process.wait(timeout=5) != 0:
            raise RuntimeError("original worker failed")
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)

    cli("restore", "listener")
    with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
        with client.makefile("rb") as stream:
            if stream.read(16).hex() != token:
                raise RuntimeError("restored listener lost its in-memory token")
            client.sendall(b"?")
            if stream.read(1) != b"!":
                raise RuntimeError("restored listener failed to answer")
    cli("verify", "listener")
    print("PASS: listener restored on original port; rejected connected dump preserved session")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        worker(Path(sys.argv[2]))
    else:
        main()
