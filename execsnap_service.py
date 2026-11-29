#!/usr/bin/env python3
"""Single-host control plane for ExecSnap.

Run this behind a TLS-terminating reverse proxy.  The service intentionally
listens on loopback by default and requires a bearer token for every endpoint
except /healthz.  Mutating checkpoint operations remain serialized: CRIU and
the content-addressed store are both single-host resources.
"""
import argparse
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import secrets
import sqlite3
import shutil
import socket
import sys
import threading
import time
import uuid
from queue import Queue

import execsnap


class Settings:
    def __init__(self, store, token_file, database, host="127.0.0.1", port=8787, log_file=None):
        self.store = Path(store).resolve()
        self.token_file = Path(token_file).resolve()
        self.database = Path(database).resolve()
        self.host = host
        self.port = port
        self.log_file = Path(log_file).resolve() if log_file else self.store / "service.log"

    @classmethod
    def from_environment(cls):
        store = os.environ.get("EXECSNAP_STORE", "/var/lib/execsnap")
        return cls(store, os.environ.get("EXECSNAP_TOKEN_FILE", f"{store}/api.token"),
                   os.environ.get("EXECSNAP_DATABASE", f"{store}/control.db"),
                   os.environ.get("EXECSNAP_LISTEN", "127.0.0.1"),
                   int(os.environ.get("EXECSNAP_PORT", "8787")),
                   os.environ.get("EXECSNAP_LOG_FILE"))


class OperationStore:
    """SQLite-backed operation ledger; safe to reopen after service restart."""
    def __init__(self, database, *, recover_running=True):
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("""CREATE TABLE IF NOT EXISTS operations (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, request_json TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('queued','running','succeeded','failed')),
                created_at REAL NOT NULL, started_at REAL, finished_at REAL,
                result_json TEXT, error TEXT, idempotency_key TEXT
            )""")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(operations)")}
            if "idempotency_key" not in columns:
                connection.execute("ALTER TABLE operations ADD COLUMN idempotency_key TEXT")
            connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS operations_idempotency_key "
                               "ON operations(idempotency_key) WHERE idempotency_key IS NOT NULL")
            # A restarted daemon never resumes a possibly half-completed CRIU action.
            if recover_running:
                connection.execute("UPDATE operations SET state='failed', finished_at=?, error=? WHERE state='running'",
                                   (time.time(), "service restarted while operation was running"))

    def _connect(self):
        return sqlite3.connect(self.database, timeout=30, isolation_level=None)

    def create(self, kind, request, *, idempotency_key=None):
        operation_id, now = str(uuid.uuid4()), time.time()
        encoded = json.dumps(request, sort_keys=True)
        with self._lock, self._connect() as connection:
            try:
                connection.execute("INSERT INTO operations(id,kind,request_json,state,created_at,idempotency_key) VALUES(?,?,?,?,?,?)",
                                   (operation_id, kind, encoded, "queued", now, idempotency_key))
            except sqlite3.IntegrityError:
                row = connection.execute("SELECT id,kind,request_json FROM operations WHERE idempotency_key=?",
                                         (idempotency_key,)).fetchone()
                if row is None or row[1] != kind or row[2] != encoded:
                    raise ValueError("Idempotency-Key was already used for a different operation")
                return row[0], False
        return operation_id, True

    def transition(self, operation_id, state, *, result=None, error=None):
        now = time.time()
        updates = {"running": ("state=?, started_at=?", (state, now)),
                   "succeeded": ("state=?, finished_at=?, result_json=?", (state, now, json.dumps(result))),
                   "failed": ("state=?, finished_at=?, error=?", (state, now, str(error)))}
        clause, values = updates[state]
        with self._lock, self._connect() as connection:
            changed = connection.execute(f"UPDATE operations SET {clause} WHERE id=? AND state IN ('queued','running')",
                                         (*values, operation_id)).rowcount
        if changed != 1:
            raise RuntimeError("invalid operation state transition")

    def get(self, operation_id):
        with self._connect() as connection:
            row = connection.execute("SELECT id,kind,request_json,state,created_at,started_at,finished_at,result_json,error "
                                     "FROM operations WHERE id=?", (operation_id,)).fetchone()
        if not row:
            return None
        keys = ("id", "kind", "request", "state", "created_at", "started_at", "finished_at", "result", "error")
        item = dict(zip(keys, row))
        item["request"] = json.loads(item["request"])
        item["result"] = json.loads(item["result"]) if item["result"] else None
        return item

    def queued_ids(self):
        with self._connect() as connection:
            return [row[0] for row in connection.execute("SELECT id FROM operations WHERE state='queued' ORDER BY created_at")]

    def state_counts(self):
        with self._connect() as connection:
            rows = connection.execute("SELECT state, COUNT(*) FROM operations GROUP BY state").fetchall()
        return {state: count for state, count in rows}

    def terminal_before(self, cutoff):
        with self._connect() as connection:
            return connection.execute(
                "SELECT id,kind,state,finished_at FROM operations "
                "WHERE state IN ('succeeded','failed') AND finished_at < ? ORDER BY finished_at", (cutoff,)
            ).fetchall()

    def prune_terminal(self, cutoff, *, apply=False):
        candidates = self.terminal_before(cutoff)
        if apply and candidates:
            with self._lock, self._connect() as connection:
                connection.execute("DELETE FROM operations WHERE state IN ('succeeded','failed') AND finished_at < ?", (cutoff,))
        return [{"id": row[0], "kind": row[1], "state": row[2], "finished_at": row[3]} for row in candidates]


class ServiceLock:
    """Advisory process lock: only one daemon may control a store."""
    def __init__(self, path):
        self.path, self.handle = Path(path), None

    def acquire(self):
        if sys.platform != "linux":
            raise RuntimeError("the production service requires Linux")
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another ExecSnap service already owns this store") from exc
        self.handle.seek(0); self.handle.truncate(); self.handle.write(str(os.getpid()) + "\n"); self.handle.flush()


class OperationWorker:
    """One worker per store: preserves CRIU/store mutation ordering."""
    def __init__(self, operations):
        self.operations = operations
        self.queue = Queue()
        for operation_id in operations.queued_ids():
            self.queue.put(operation_id)
        self.thread = threading.Thread(target=self._run, name="execsnap-worker", daemon=True)
        self.thread.start()

    def submit(self, operation_id):
        self.queue.put(operation_id)

    def _run(self):
        while True:
            operation_id = self.queue.get()
            try:
                item = self.operations.get(operation_id)
                if item and item["state"] == "queued":
                    run_operation(self.operations, operation_id, item["request"])
            except Exception:
                logging.exception("worker_failure", extra={"event": "worker_failure", "detail": operation_id})
            finally:
                self.queue.task_done()


def load_token(path):
    if not path.is_file() or path.is_symlink():
        raise RuntimeError(f"API token file is missing or unsafe: {path}")
    # Windows does not expose POSIX mode bits. The daemon itself refuses to
    # start outside Linux, where this permission check is enforceable.
    if sys.platform == "linux" and path.stat().st_mode & 0o077:
        raise RuntimeError("API token file must not be readable by group or other users")
    token = path.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise RuntimeError("API token must contain at least 32 characters")
    return token


def readiness(settings):
    problems = []
    if shutil.which("criu") is None:
        problems.append("CRIU is not installed or not on PATH")
    try:
        settings.store.mkdir(parents=True, exist_ok=True)
        probe = settings.store / ".readiness-probe"
        with probe.open("w", encoding="utf-8") as file:
            file.write("ok\n")
            file.flush()
            os.fsync(file.fileno())
        probe.unlink()
    except OSError as exc:
        problems.append(f"store is not writable: {exc}")
    return problems


def render_metrics(operations, store):
    usage = shutil.disk_usage(store)
    counts = operations.state_counts()
    lines = ["# HELP execsnap_operations Number of durable control-plane operations by state.",
             "# TYPE execsnap_operations gauge"]
    for state in ("queued", "running", "succeeded", "failed"):
        lines.append(f'execsnap_operations{{state="{state}"}} {counts.get(state, 0)}')
    lines.extend(["# HELP execsnap_store_bytes Store filesystem capacity and usage.", "# TYPE execsnap_store_bytes gauge",
                  f'execsnap_store_bytes{{kind="total"}} {usage.total}',
                  f'execsnap_store_bytes{{kind="used"}} {usage.used}',
                  f'execsnap_store_bytes{{kind="free"}} {usage.free}'])
    return "\n".join(lines) + "\n"


def make_handler(settings, operations, worker, token):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ExecSnap/1"

        def log_message(self, format, *args):
            logging.info("http_request", extra={"event": "http_request", "detail": format % args})

        def _send(self, code, body):
            payload = json.dumps(body, separators=(",", ":")).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload))); self.send_header("Cache-Control", "no-store")
            self.end_headers(); self.wfile.write(payload)

        def _send_text(self, code, payload, content_type):
            encoded = payload.encode()
            self.send_response(code); self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(encoded))); self.send_header("Cache-Control", "no-store")
            self.end_headers(); self.wfile.write(encoded)

        def _authorized(self):
            supplied = self.headers.get("Authorization", "")
            return supplied.startswith("Bearer ") and secrets.compare_digest(supplied[7:], token)

        def _body(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise ValueError("invalid Content-Length")
            if length <= 0 or length > 64 * 1024:
                raise ValueError("request body must be between 1 and 65536 bytes")
            value = json.loads(self.rfile.read(length))
            if not isinstance(value, dict):
                raise ValueError("request body must be a JSON object")
            return value

        def do_GET(self):
            if self.path == "/healthz":
                return self._send(HTTPStatus.OK, {"status": "ok"})
            if not self._authorized():
                return self._send(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            if self.path == "/readyz":
                problems = readiness(settings)
                code = HTTPStatus.OK if not problems else HTTPStatus.SERVICE_UNAVAILABLE
                return self._send(code, {"status": "ready" if not problems else "not_ready", "store": str(settings.store), "problems": problems})
            if self.path == "/metrics":
                return self._send_text(HTTPStatus.OK, render_metrics(operations, settings.store), "text/plain; version=0.0.4")
            prefix = "/v1/operations/"
            if self.path.startswith(prefix):
                item = operations.get(self.path[len(prefix):])
                return self._send(HTTPStatus.OK, item) if item else self._send(HTTPStatus.NOT_FOUND, {"error": "operation not found"})
            self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self):
            if not self._authorized():
                return self._send(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            if self.path != "/v1/operations":
                return self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})
            try:
                request = self._body()
                validate_request(request)
                kind = request["kind"]
                key = self.headers.get("Idempotency-Key")
                if key is not None and (not 1 <= len(key) <= 128 or not key.replace("-", "").replace("_", "").isalnum()):
                    raise ValueError("Idempotency-Key must contain 1-128 letters, digits, hyphens, or underscores")
                operation_id, created = operations.create(kind, request, idempotency_key=key)
                if created and worker is not None:
                    worker.submit(operation_id)
                item = operations.get(operation_id)
                self._send(HTTPStatus.ACCEPTED, {"id": operation_id, "state": item["state"], "deduplicated": not created})
            except (ValueError, json.JSONDecodeError) as exc:
                self._send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    return Handler


def validate_snapshot(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a snapshot name")
    execsnap.snapshot_path(value)


def validate_request(request):
    kind = request.get("kind")
    if kind not in ("verify", "fsck", "checkpoint", "restore", "branch", "stop", "prune_operations"):
        raise ValueError("unsupported operation kind")
    if kind == "fsck":
        return
    if kind == "prune_operations":
        if type(request.get("retain_days")) is not int or request["retain_days"] < 1:
            raise ValueError("prune_operations requires retain_days of at least 1")
        if "apply" in request and type(request["apply"]) is not bool:
            raise ValueError("apply must be a boolean")
        return
    if kind == "checkpoint":
        validate_snapshot(request.get("name"), "name")
        if type(request.get("pid")) is not int or request["pid"] <= 1:
            raise ValueError("checkpoint requires a PID greater than 1")
        files = request.get("files")
        if files is not None and (not isinstance(files, str) or not files.startswith("/")):
            raise ValueError("files must be an absolute path when supplied")
        return
    if kind == "branch":
        validate_snapshot(request.get("source"), "source")
        validate_snapshot(request.get("name"), "name")
        return
    if kind == "stop":
        validate_snapshot(request.get("name"), "name")
        return
    validate_snapshot(request.get("snapshot" if kind == "verify" else "name"), "snapshot" if kind == "verify" else "name")
    if kind == "restore" and type(request.get("sandbox", False)) is not bool:
        raise ValueError("sandbox must be a boolean")


def run_operation(operations, operation_id, request):
    from store_lock import locked
    with locked(execsnap.ROOT):
        return _run_operation(operations, operation_id, request)


def _run_operation(operations, operation_id, request):
    operations.transition(operation_id, "running")
    try:
        if request["kind"] == "verify":
            execsnap.verify(argparse.Namespace(name=request["snapshot"]))
            result = {"snapshot": request["snapshot"], "verified": True}
        elif request["kind"] == "fsck":
            report = execsnap.audit_store()
            if not report["ok"]:
                raise RuntimeError("store integrity check failed")
            result = report
        elif request["kind"] == "checkpoint":
            execsnap.checkpoint(argparse.Namespace(pid=request["pid"], name=request["name"], files=request.get("files")))
            result = {"snapshot": request["name"], "checkpointed": True}
        elif request["kind"] == "restore":
            pid = execsnap.restore(argparse.Namespace(name=request["name"], sandbox=request.get("sandbox", False)))
            result = {"snapshot": request["name"], "restored_pid": pid}
        elif request["kind"] == "branch":
            execsnap.branch(argparse.Namespace(source=request["source"], name=request["name"]))
            result = {"source": request["source"], "snapshot": request["name"], "branched": True}
        elif request["kind"] == "prune_operations":
            cutoff = time.time() - request["retain_days"] * 86400
            candidates = operations.prune_terminal(cutoff, apply=request.get("apply", False))
            result = {"retain_days": request["retain_days"], "apply": request.get("apply", False),
                      "candidate_count": len(candidates), "candidates": candidates}
        else:
            execsnap.stop_run(argparse.Namespace(name=request["name"]))
            result = {"run": request["name"], "stopped": True}
        operations.transition(operation_id, "succeeded", result=result)
    except Exception as exc:  # Persist the failure; do not leak traceback through the API.
        logging.exception("operation_failed", extra={"event": "operation_failed", "detail": operation_id})
        operations.transition(operation_id, "failed", error=exc)


def configure_logging(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=10 * 1024 * 1024, backupCount=5)
    handler.setFormatter(logging.Formatter('{"time":"%(asctime)s","level":"%(levelname)s","event":"%(event)s","detail":"%(detail)s"}'))
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def main():
    parser = argparse.ArgumentParser(description="ExecSnap single-host control plane")
    parser.add_argument("--host"); parser.add_argument("--port", type=int)
    parser.add_argument("--role", choices=("combined", "api", "worker"), default="combined")
    args = parser.parse_args()
    settings = Settings.from_environment()
    if args.host: settings.host = args.host
    if args.port: settings.port = args.port
    if settings.host not in ("127.0.0.1", "::1"):
        parser.error("refusing non-loopback bind; place TLS and access control at a reverse proxy")
    configure_logging(settings.log_file)
    execsnap.ROOT = settings.store
    if args.role != "api":
        lock = ServiceLock(settings.store / "service.lock")
        lock.acquire()
    problems = readiness(settings)
    if problems:
        parser.error("; ".join(problems))
    operations = OperationStore(settings.database, recover_running=args.role != "api")
    if args.role == "worker":
        address = os.environ.get("NOTIFY_SOCKET")
        if address:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
                notify.sendto(b"READY=1", address.replace("@", "\0", 1) if address.startswith("@") else address)
        while True:
            pending = operations.queued_ids()
            if not pending:
                time.sleep(0.25)
            for operation_id in pending:
                item = operations.get(operation_id)
                run_operation(operations, operation_id, item["request"])
    token = load_token(settings.token_file)
    worker = OperationWorker(operations) if args.role == "combined" else None
    server = ThreadingHTTPServer((settings.host, settings.port), make_handler(settings, operations, worker, token))
    logging.info("service_started", extra={"event": "service_started", "detail": f"{settings.host}:{settings.port}"})
    server.serve_forever()


if __name__ == "__main__":
    main()
