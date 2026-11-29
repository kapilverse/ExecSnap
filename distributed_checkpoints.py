"""Durable group checkpoint barrier for isolated managed executions."""
import hashlib
import json
import uuid

from coordination import Conflict, identifier, name


class CheckpointSets:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        with coordinator.connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS checkpoint_sets(
                    id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, request_key TEXT UNIQUE NOT NULL,
                    request TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
                    deadline REAL NOT NULL, updated REAL NOT NULL, manifest TEXT, error TEXT);
                CREATE TABLE IF NOT EXISTS checkpoint_members(
                    checkpoint TEXT NOT NULL, job TEXT NOT NULL, node TEXT NOT NULL,
                    session TEXT NOT NULL, fence TEXT NOT NULL, snapshot TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'waiting', artifact TEXT, error TEXT,
                    active INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(checkpoint,job));
                CREATE UNIQUE INDEX IF NOT EXISTS checkpoint_job_owner
                    ON checkpoint_members(job) WHERE active=1;
            """)

    def create(self, label, jobs, key, timeout=120):
        name(label)
        name(key)
        if (not isinstance(jobs, list) or not 1 <= len(jobs) <= 32
                or any(not isinstance(job, str) for job in jobs) or len(set(jobs)) != len(jobs)):
            raise ValueError("select 1–32 distinct running jobs")
        for job in jobs:
            name(job)
        if type(timeout) is not int or not 5 <= timeout <= 3600:
            raise ValueError("checkpoint timeout must be between 5 and 3600 seconds")
        request = json.dumps({"name": label, "jobs": sorted(jobs), "timeout": timeout}, sort_keys=True)
        c = self.coordinator
        with c.transaction() as connection:
            c._expire(connection)
            existing = connection.execute("SELECT * FROM checkpoint_sets WHERE request_key=?", (key,)).fetchone()
            if existing:
                if existing["request"] != request:
                    raise Conflict("checkpoint request key already used")
                return self._item(connection, existing)
            if connection.execute("SELECT 1 FROM checkpoint_sets WHERE name=?", (label,)).fetchone():
                raise Conflict("checkpoint set name already reserved")
            members = []
            for job in sorted(jobs):
                row = connection.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
                if row is None or row["state"] != "running" or row["stop_requested"]:
                    raise Conflict("all checkpoint participants must be running with current ownership")
                if connection.execute("SELECT 1 FROM checkpoint_members WHERE job=? AND active=1", (job,)).fetchone():
                    raise Conflict("a participant already belongs to an unreleased checkpoint barrier")
                members.append(row)
            now, checkpoint = c.clock(), uuid.uuid4().hex
            connection.execute(
                "INSERT INTO checkpoint_sets(id,name,request_key,request,state,created,deadline,updated) "
                "VALUES(?,?,?,?,?,?,?,?)", (checkpoint, label, key, request, "freezing", now, now + timeout, now))
            for row in members:
                snapshot = "cp-" + checkpoint + "-" + row["id"]
                connection.execute(
                    "INSERT INTO checkpoint_members(checkpoint,job,node,session,fence,snapshot) VALUES(?,?,?,?,?,?)",
                    (checkpoint, row["id"], row["node"], row["session"], row["fence"], snapshot))
            return self._item(connection, connection.execute(
                "SELECT * FROM checkpoint_sets WHERE id=?", (checkpoint,)).fetchone())

    @staticmethod
    def _item(connection, row):
        item = dict(row)
        item["request"] = json.loads(item["request"])
        item["manifest"] = json.loads(item["manifest"]) if item["manifest"] else None
        item["manifest_hash"] = (hashlib.sha256(
            json.dumps(item["manifest"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                                 if item["manifest"] else None)
        members = []
        for member in connection.execute("SELECT * FROM checkpoint_members WHERE checkpoint=? ORDER BY job", (row["id"],)):
            value = dict(member)
            value["artifact"] = json.loads(value["artifact"]) if value["artifact"] else None
            members.append(value)
        item["members"] = members
        item["released"] = all(not member["active"] for member in members)
        return item

    def _abort(self, connection, checkpoint, error):
        connection.execute(
            "UPDATE checkpoint_sets SET state='aborted',error=?,updated=? WHERE id=? AND state IN ('freezing','capturing')",
            (error, self.coordinator.clock(), checkpoint))

    def abort(self, checkpoint):
        name(checkpoint)
        with self.coordinator.transaction() as connection:
            row = connection.execute("SELECT state FROM checkpoint_sets WHERE id=?", (checkpoint,)).fetchone()
            if row is None:
                raise ValueError("checkpoint set not found")
            if row["state"] == "committed":
                raise Conflict("a committed checkpoint decision is immutable")
            self._abort(connection, checkpoint, "operator requested abort")

    def abort_job(self, connection, job, *, fenced=False):
        rows = connection.execute(
            "SELECT checkpoint FROM checkpoint_members WHERE job=? AND active=1", (job,)).fetchall()
        for row in rows:
            self._abort(connection, row["checkpoint"], "participant execution was stopped or fenced")
        if fenced:
            connection.execute("UPDATE checkpoint_members SET state='released',active=0 WHERE job=? AND active=1", (job,))

    def advance(self, connection):
        c = self.coordinator
        sets = connection.execute(
            "SELECT * FROM checkpoint_sets WHERE state IN ('freezing','capturing')").fetchall()
        for group in sets:
            members = connection.execute(
                "SELECT m.*,j.state AS job_state,j.stop_requested,j.node AS owner_node,"
                "j.session AS owner_session,j.fence AS owner_fence "
                "FROM checkpoint_members m LEFT JOIN jobs j ON m.job=j.id WHERE m.checkpoint=?",
                (group["id"],)).fetchall()
            if len(members) != len(json.loads(group["request"])["jobs"]):
                self._abort(connection, group["id"], "checkpoint participant record is missing")
                continue
            if c.clock() >= group["deadline"]:
                self._abort(connection, group["id"], "checkpoint barrier deadline expired")
                continue
            if any(member["job_state"] != "running" or member["stop_requested"]
                   or (member["node"], member["session"], member["fence"]) !=
                   (member["owner_node"], member["owner_session"], member["owner_fence"])
                   or member["state"] == "failed" for member in members):
                self._abort(connection, group["id"], "participant ownership or checkpoint preparation failed")
                continue
            if group["state"] == "freezing" and all(member["state"] == "frozen" for member in members):
                connection.execute("UPDATE checkpoint_sets SET state='capturing',updated=? WHERE id=?",
                                   (c.clock(), group["id"]))
            elif group["state"] == "capturing" and all(member["state"] == "prepared" for member in members):
                manifest = {"version": 1, "cluster": c.cluster_id(), "checkpoint": group["id"],
                            "name": group["name"], "consistency": "isolated-frozen-barrier",
                            "participants": [
                                {"job": member["job"], "node": member["node"], "session": member["session"],
                                 "fence": member["fence"], **json.loads(member["artifact"])} for member in members]}
                connection.execute("UPDATE checkpoint_sets SET state='committed',manifest=?,updated=? WHERE id=?",
                                   (json.dumps(manifest, sort_keys=True), c.clock(), group["id"]))

    def reports(self, connection, node, session, reports):
        if not isinstance(reports, list) or len(reports) > 128:
            raise ValueError("invalid checkpoint reports")
        for report in reports:
            if not isinstance(report, dict) or set(report) - {"checkpoint", "job", "fence", "state", "artifact", "error"}:
                raise ValueError("invalid checkpoint report")
            for field in ("checkpoint", "job", "fence"):
                name(report.get(field))
            member = connection.execute(
                "SELECT m.*,s.state AS set_state FROM checkpoint_members m "
                "JOIN checkpoint_sets s ON m.checkpoint=s.id WHERE m.checkpoint=? AND m.job=?",
                (report["checkpoint"], report["job"])).fetchone()
            if member is None or (member["node"], member["session"], member["fence"]) != (node, session, report["fence"]):
                raise Conflict("stale or foreign checkpoint report")
            state = report.get("state")
            if state not in ("frozen", "prepared", "released", "failed"):
                raise ValueError("invalid checkpoint participant state")
            if member["state"] == "released":
                if state != "released":
                    raise Conflict("released checkpoint participant cannot reopen")
                continue
            if state == "released" and member["set_state"] not in ("committed", "aborted"):
                raise Conflict("checkpoint participant released before global decision")
            if state == "frozen" and member["state"] in ("prepared", "failed"):
                continue  # Duplicate earlier acknowledgement cannot downgrade progress.
            artifact = member["artifact"]
            if state == "prepared":
                if member["set_state"] == "freezing":
                    raise Conflict("capture started before the global freeze barrier")
                value = report.get("artifact")
                if (not isinstance(value, dict) or not {"snapshot", "object", "files_object"} <= set(value)
                        or set(value) - {"snapshot", "object", "files_object", "identity"}
                        or value["snapshot"] != member["snapshot"]):
                    raise ValueError("invalid checkpoint artifact")
                identifier(value["object"])
                if "identity" in value:
                    identifier(value["identity"])
                from execsnap import valid_files_key
                if not valid_files_key(value["files_object"]):
                    raise ValueError("invalid checkpoint filesystem identity")
                encoded = json.dumps(value, sort_keys=True)
                if artifact is not None and artifact != encoded:
                    raise Conflict("prepared checkpoint artifact changed")
                artifact = encoded
            error = report.get("error")
            if error is not None and (not isinstance(error, str) or len(error) > 4096):
                raise ValueError("invalid checkpoint failure")
            connection.execute(
                "UPDATE checkpoint_members SET state=?,artifact=?,error=?,active=? WHERE checkpoint=? AND job=?",
                (state, artifact, error, state != "released", report["checkpoint"], report["job"]))
            if state == "failed":
                self._abort(connection, report["checkpoint"], error or "participant checkpoint failed")
        self.advance(connection)

    def actions(self, connection, node, session):
        rows = connection.execute(
            "SELECT m.*,s.state AS set_state,s.deadline FROM checkpoint_members m "
            "JOIN checkpoint_sets s ON m.checkpoint=s.id WHERE m.node=? AND m.session=? AND m.active=1",
            (node, session)).fetchall()
        result = []
        for row in rows:
            action = {"freezing": "freeze", "capturing": "capture", "committed": "release", "aborted": "release"}[row["set_state"]]
            result.append({**dict(row), "action": action,
                           "remaining_seconds": max(0, row["deadline"] - self.coordinator.clock())})
        return result

    def list(self):
        with self.coordinator.transaction() as connection:
            self.coordinator._expire(connection)
            return [self._item(connection, row) for row in connection.execute(
                "SELECT * FROM checkpoint_sets ORDER BY created,id")]

    def get(self, checkpoint):
        name(checkpoint)
        with self.coordinator.transaction() as connection:
            self.coordinator._expire(connection)
            row = connection.execute("SELECT * FROM checkpoint_sets WHERE id=?", (checkpoint,)).fetchone()
            if row is None:
                raise ValueError("checkpoint set not found")
            return self._item(connection, row)
