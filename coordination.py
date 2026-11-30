"""Durable single-coordinator scheduling and execution ownership."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
import uuid

ACTIVE = ("assigned", "prepared", "running", "stopping", "unknown")
TERMINAL = ("completed", "failed", "cancelled")


class Conflict(ValueError):
    pass


class Unauthorized(ValueError):
    pass


def name(value):
    if not isinstance(value, str) or not re.fullmatch("[A-Za-z0-9_-]{1,128}", value):
        raise ValueError("names must contain 1–128 letters, digits, hyphens or underscores")
    return value


def labels(value):
    if not isinstance(value, dict) or len(value) > 32:
        raise ValueError("labels must be an object with at most 32 entries")
    for key, item in value.items():
        name(key)
        if not isinstance(item, str) or len(item) > 128:
            raise ValueError("label values must be strings of at most 128 characters")
    return value


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("invalid checkpoint identity")
    return value


def snapshot_identity(ref):
    if ref.get("backend", "criu") != "criu" or not ref.get("migration_profile") or not ref.get("files_object"):
        raise ValueError("cluster execution requires a migration-compatible checkpoint")
    fields = {key: ref.get(key) for key in ("object", "files_object", "files_source", "migration_profile")}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


class Coordinator:
    def __init__(self, database, *, lease_seconds=20, clock=time.time):
        if type(lease_seconds) is not int or not 5 <= lease_seconds <= 300:
            raise ValueError("lease seconds must be between 5 and 300")
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.lease_seconds = lease_seconds
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS cluster_config(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS nodes(
                    id TEXT PRIMARY KEY, token_hash TEXT NOT NULL, labels TEXT NOT NULL,
                    capacity INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    session TEXT, boot TEXT, last_seen REAL, catalog TEXT NOT NULL DEFAULT '{}');
                CREATE TABLE IF NOT EXISTS jobs(
                    id TEXT PRIMARY KEY, request_key TEXT UNIQUE NOT NULL, request TEXT NOT NULL,
                    run TEXT UNIQUE NOT NULL, state TEXT NOT NULL, node TEXT, session TEXT,
                    fence TEXT, stop_requested INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL, updated REAL NOT NULL, error TEXT);
                CREATE TABLE IF NOT EXISTS events(
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL,
                    state TEXT NOT NULL, at REAL NOT NULL, detail TEXT);
            """)
            if 'capabilities' not in {row[1] for row in connection.execute('PRAGMA table_info(nodes)')}:
                connection.execute("ALTER TABLE nodes ADD COLUMN capabilities TEXT NOT NULL DEFAULT '[]'")
            connection.execute("INSERT OR IGNORE INTO cluster_config VALUES('id',?)", (uuid.uuid4().hex,))
        from distributed_checkpoints import CheckpointSets
        self.checkpoints = CheckpointSets(self)
        from distributed_recovery import RecoverySets
        self.recoveries = RecoverySets(self)

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.database, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA synchronous=FULL")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self):
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def cluster_id(self):
        with self.connect() as connection:
            return connection.execute("SELECT value FROM cluster_config WHERE key='id'").fetchone()[0]

    def _event(self, connection, job, state, detail=None):
        connection.execute("INSERT INTO events(job,state,at,detail) VALUES(?,?,?,?)",
                           (job, state, self.clock(), detail))

    def _expire(self, connection):
        now = self.clock()
        rows = connection.execute(
            "SELECT j.id FROM jobs j JOIN nodes n ON j.node=n.id "
            "WHERE j.state IN ('assigned','prepared','running','stopping') AND n.last_seen<=?",
            (now - self.lease_seconds,)).fetchall()
        for row in rows:
            connection.execute("UPDATE jobs SET state='unknown',updated=?,error=? WHERE id=?",
                               (now, "node heartbeat expired; ownership retained", row["id"]))
            self._event(connection, row["id"], "unknown", "heartbeat expired")
        self.checkpoints.advance(connection)
        self.recoveries.advance(connection)

    def add_node(self, node, token, capacity, node_labels):
        name(node)
        if not isinstance(token, str) or len(token) < 32 or len(token) > 256:
            raise ValueError("node token must contain 32–256 characters")
        if type(capacity) is not int or not 1 <= capacity <= 128:
            raise ValueError("capacity must be between 1 and 128")
        encoded = json.dumps(labels(node_labels), sort_keys=True)
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.transaction() as connection:
            existing = connection.execute("SELECT * FROM nodes WHERE id=?", (node,)).fetchone()
            if existing:
                if (existing["token_hash"], existing["capacity"], existing["labels"]) != (digest, capacity, encoded):
                    raise Conflict("node already exists with different enrollment settings")
                return
            connection.execute("INSERT INTO nodes(id,token_hash,labels,capacity) VALUES(?,?,?,?)",
                               (node, digest, encoded, capacity))

    def authenticate(self, node, token):
        with self.connect() as connection:
            row = connection.execute("SELECT token_hash FROM nodes WHERE id=?", (node,)).fetchone()
        supplied = hashlib.sha256(token.encode()).hexdigest()
        if row is None or not secrets.compare_digest(row[0], supplied):
            raise Unauthorized("invalid node credentials")

    def rotate_node_token(self, node, token):
        name(node)
        if not isinstance(token, str) or not 32 <= len(token) <= 256:
            raise ValueError('node token must contain 32–256 characters')
        with self.transaction() as connection:
            if not connection.execute('UPDATE nodes SET token_hash=? WHERE id=?',
                                      (hashlib.sha256(token.encode()).hexdigest(), node)).rowcount:
                raise ValueError('node not found')
            self._event(connection, 'node-' + node, 'credential_rotated')

    def submit(self, request, key):
        if not isinstance(request, dict) or set(request) - {"snapshot", "identity", "run", "labels", "node"}:
            raise ValueError("invalid execution request")
        for field in ("snapshot", "run"):
            name(request.get(field))
        identifier(request.get("identity"))
        labels(request.get("labels", {}))
        if request.get("node") is not None:
            name(request["node"])
        name(key)
        encoded = json.dumps(request, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self.transaction() as connection:
            existing = connection.execute("SELECT * FROM jobs WHERE request_key=?", (key,)).fetchone()
            if existing:
                if existing["request"] != encoded:
                    raise Conflict("request key already used for a different execution")
                return self._job(existing)
            if connection.execute("SELECT 1 FROM jobs WHERE run=?", (request["run"],)).fetchone():
                raise Conflict("execution run name already reserved")
            job = uuid.uuid4().hex
            now = self.clock()
            connection.execute(
                "INSERT INTO jobs(id,request_key,request,run,state,created,updated) VALUES(?,?,?,?,?,?,?)",
                (job, key, encoded, request["run"], "queued", now, now))
            self._event(connection, job, "queued")
            return self._job(connection.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone())

    @staticmethod
    def _job(row):
        result = dict(row)
        result["request"] = json.loads(result["request"])
        result["stop_requested"] = bool(result["stop_requested"])
        return result

    def heartbeat(self, node, request):
        if (not isinstance(request, dict) or not {"session", "boot", "catalog", "reports"} <= set(request)
                or set(request) - {"session", "boot", "catalog", "reports", "checkpoint_reports", "capabilities"}):
            raise ValueError("invalid heartbeat")
        session, boot = name(request["session"]), name(request["boot"])
        catalog, reports = request["catalog"], request["reports"]
        capabilities = request.get('capabilities', [])
        if (not isinstance(capabilities, list) or len(capabilities) > 16
                or any(not isinstance(item, str) or len(item) > 128 for item in capabilities)):
            raise ValueError('invalid node capabilities')
        if not isinstance(catalog, dict) or len(catalog) > 128:
            raise ValueError("catalog must contain at most 128 checkpoints")
        for snapshot, identity in catalog.items():
            name(snapshot)
            identifier(identity)
        if not isinstance(reports, list) or len(reports) > 128:
            raise ValueError("invalid execution reports")
        with self.transaction() as connection:
            self._expire(connection)
            owner = connection.execute("SELECT * FROM nodes WHERE id=?", (node,)).fetchone()
            if owner is None:
                raise Unauthorized("node is not enrolled")
            if (owner["session"], owner["boot"]) != (session, boot):
                if connection.execute("SELECT 1 FROM jobs WHERE node=? AND state IN (?,?,?,?,?)",
                                      (node, *ACTIVE)).fetchone():
                    raise Conflict("node session changed while execution ownership is unresolved")
            for report in reports:
                if not isinstance(report, dict) or set(report) - {"id", "fence", "state", "error"}:
                    raise ValueError("invalid execution report")
                name(report.get("id"))
                name(report.get("fence"))
                job = connection.execute("SELECT * FROM jobs WHERE id=?", (report["id"],)).fetchone()
                if (job is None or (job["node"], job["session"], job["fence"]) !=
                        (node, session, report.get("fence"))):
                    raise Conflict("stale or foreign execution report")
                state = report.get("state")
                if state not in ("prepared", "running", "completed", "failed", "unknown"):
                    raise ValueError("invalid reported execution state")
                self.recoveries.validate_report(connection, job, state)
                next_state = "cancelled" if job["stop_requested"] and state in ("completed", "failed") else state
                if job["state"] in TERMINAL:
                    if job["state"] != next_state:
                        raise Conflict("terminal execution cannot be reopened")
                    continue
                error = report.get("error")
                if error is not None and (not isinstance(error, str) or len(error) > 4096):
                    raise ValueError("invalid execution error")
                next_state = "stopping" if job["stop_requested"] and state in ("prepared", "running") else next_state
                connection.execute("UPDATE jobs SET state=?,updated=?,error=? WHERE id=?",
                                   (next_state, self.clock(), error, job["id"]))
                if next_state != job["state"]:
                    self._event(connection, job["id"], next_state, error)
            self.checkpoints.reports(connection, node, session, request.get("checkpoint_reports", []))
            connection.execute("UPDATE nodes SET session=?,boot=?,last_seen=?,catalog=?,capabilities=? WHERE id=?",
                               (session, boot, self.clock(), json.dumps(catalog, sort_keys=True), json.dumps(capabilities), node))
            self.recoveries.advance(connection)
            occupied = connection.execute("SELECT COUNT(*) FROM jobs WHERE node=? AND state IN (?,?,?,?,?)",
                                          (node, *ACTIVE)).fetchone()[0]
            if owner["enabled"]:
                node_labels = json.loads(owner["labels"])
                for job in connection.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY created,id").fetchall():
                    if occupied >= owner["capacity"]:
                        break
                    wanted = json.loads(job["request"])
                    if (wanted.get("node") not in (None, node)
                            or any(node_labels.get(key) != value for key, value in wanted.get("labels", {}).items())
                            or catalog.get(wanted["snapshot"]) != wanted["identity"]):
                        continue
                    connection.execute("UPDATE jobs SET state='assigned',node=?,session=?,fence=?,updated=? WHERE id=?",
                                       (node, session, uuid.uuid4().hex, self.clock(), job["id"]))
                    self._event(connection, job["id"], "assigned", node)
                    occupied += 1
            jobs = connection.execute("SELECT * FROM jobs WHERE node=? AND session=? AND state IN (?,?,?,?,?)",
                                      (node, session, *ACTIVE)).fetchall()
            return {"cluster": self.cluster_id(), "lease_seconds": self.lease_seconds,
                    "jobs": [self._job(row) for row in jobs if not json.loads(row['request']).get('recovery')
                             or 'paused-group-restore-v1' in capabilities],
                    "checkpoints": self.checkpoints.actions(connection, node, session),
                    "release_jobs": self.recoveries.releases(connection, node, session)}

    def list_nodes(self):
        with self.transaction() as connection:
            self._expire(connection)
            rows = connection.execute(
                "SELECT id,labels,capacity,enabled,session,boot,last_seen,catalog,capabilities FROM nodes ORDER BY id").fetchall()
            result = []
            for row in rows:
                node = dict(row)
                node["labels"] = json.loads(node["labels"])
                node["catalog"] = json.loads(node["catalog"])
                node['capabilities'] = json.loads(node['capabilities'])
                node["occupied"] = connection.execute(
                    "SELECT COUNT(*) FROM jobs WHERE node=? AND state IN (?,?,?,?,?)",
                    (node["id"], *ACTIVE)).fetchone()[0]
                node["online"] = node["last_seen"] is not None and node["last_seen"] > self.clock() - self.lease_seconds
                result.append(node)
            return result

    def list_jobs(self):
        with self.transaction() as connection:
            self._expire(connection)
            return [self._job(row) for row in connection.execute("SELECT * FROM jobs ORDER BY created,id")]

    def operational_status(self):
        """Bounded, secret-free counts suitable for monitoring collectors."""
        with self.transaction() as connection:
            self._expire(connection)
            counts = {}
            for table in ('jobs', 'checkpoint_sets', 'recovery_sets'):
                counts[table] = {row['state']: row['count'] for row in connection.execute(
                    'SELECT state, COUNT(*) AS count FROM ' + table + ' GROUP BY state')}
            counts['nodes'] = dict(connection.execute(
                'SELECT COUNT(*) AS total, SUM(CASE WHEN last_seen>? THEN 1 ELSE 0 END) AS online FROM nodes',
                (self.clock() - self.lease_seconds,)).fetchone())
            counts['nodes']['online'] = counts['nodes']['online'] or 0
            return counts

    def lookup_request(self, kind, key):
        """Read-only reconciliation of an operation after a lost create response."""
        name(key)
        tables = {'jobs': 'jobs', 'checkpoints': 'checkpoint_sets', 'recoveries': 'recovery_sets'}
        if kind not in tables:
            raise ValueError('unknown request kind')
        with self.transaction() as connection:
            self._expire(connection)
            row = connection.execute('SELECT * FROM ' + tables[kind] + ' WHERE request_key=?', (key,)).fetchone()
            if row is None:
                return None
            if kind == 'jobs':
                return self._job(row)
            manager = self.checkpoints if kind == 'checkpoints' else self.recoveries
            return manager._item(connection, row)

    def history(self, job):
        name(job)
        with self.connect() as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM events WHERE job=? ORDER BY sequence", (job,))]

    def cancel(self, job):
        name(job)
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
            if row is None:
                raise ValueError("execution not found")
            if row["state"] in TERMINAL:
                return
            self.checkpoints.abort_job(connection, job)
            state = "cancelled" if row["state"] in ("queued", "held") else "stopping"
            connection.execute("UPDATE jobs SET state=?,stop_requested=1,updated=? WHERE id=?",
                               (state, self.clock(), job))
            self._event(connection, job, state)

    def fence(self, job, confirmed_stopped):
        if confirmed_stopped is not True:
            raise ValueError("confirm execution is stopped before releasing its ownership")
        name(job)
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
            if row is None:
                raise ValueError("execution not found")
            if row["state"] in TERMINAL:
                return
            self.checkpoints.abort_job(connection, job, fenced=True)
            connection.execute("UPDATE jobs SET state='failed',fence=?,updated=?,error=? WHERE id=?",
                               (uuid.uuid4().hex, self.clock(), "operator confirmed execution stopped", job))
            self._event(connection, job, "failed", "operator fence confirmation")

    def enable(self, node, enabled):
        name(node)
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        with self.transaction() as connection:
            if not connection.execute("UPDATE nodes SET enabled=? WHERE id=?", (enabled, node)).rowcount:
                raise ValueError("node not found")
