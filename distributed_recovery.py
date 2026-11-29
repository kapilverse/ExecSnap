"""Durable, node-local group restore with a paused preparation barrier."""
import json
import uuid

from coordination import ACTIVE, TERMINAL, Conflict, identifier, name


class RecoverySets:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        with coordinator.connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS recovery_sets(
                    id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, request_key TEXT UNIQUE NOT NULL,
                    request TEXT NOT NULL, checkpoint TEXT NOT NULL, manifest_hash TEXT NOT NULL,
                    mode TEXT NOT NULL, state TEXT NOT NULL, decision TEXT, created REAL NOT NULL,
                    deadline REAL NOT NULL, updated REAL NOT NULL, error TEXT);
                CREATE TABLE IF NOT EXISTS recovery_members(
                    recovery TEXT NOT NULL, source_job TEXT NOT NULL, job TEXT UNIQUE NOT NULL,
                    node TEXT NOT NULL, snapshot TEXT NOT NULL, identity TEXT NOT NULL,
                    PRIMARY KEY(recovery,source_job));
            """)

    def create(self, checkpoint, label, mode, key, timeout=120):
        for value in (checkpoint, label, key):
            name(value)
        if mode not in ('branch', 'rollback'):
            raise ValueError('recovery mode must be branch or rollback')
        if type(timeout) is not int or not 5 <= timeout <= 3600:
            raise ValueError('recovery timeout must be between 5 and 3600 seconds')
        encoded = json.dumps(dict(checkpoint=checkpoint, name=label, mode=mode, timeout=timeout), sort_keys=True)
        c = self.coordinator
        with c.transaction() as connection:
            c._expire(connection)
            existing = connection.execute('SELECT * FROM recovery_sets WHERE request_key=?', (key,)).fetchone()
            if existing:
                if existing['request'] != encoded:
                    raise Conflict('recovery key already used for a different request')
                return self._item(connection, existing)
            if connection.execute('SELECT 1 FROM recovery_sets WHERE name=?', (label,)).fetchone():
                raise Conflict('recovery name already reserved')
            row = connection.execute('SELECT * FROM checkpoint_sets WHERE id=?', (checkpoint,)).fetchone()
            if row is None or row['state'] != 'committed':
                raise Conflict('recovery requires a committed checkpoint set')
            group = c.checkpoints._item(connection, row)
            if not group['released']:
                raise Conflict('checkpoint participants have not finished release')
            manifest = group['manifest']
            if (manifest.get('version') != 1 or manifest.get('cluster') != c.cluster_id()
                    or manifest.get('consistency') != 'isolated-frozen-barrier'):
                raise Conflict('unsupported checkpoint manifest')
            participants = manifest['participants']
            if (not 1 <= len(participants) <= 32
                    or {p['job'] for p in participants} != set(group['request']['jobs'])
                    or len({p['job'] for p in participants}) != len(participants)):
                raise Conflict('checkpoint manifest is incomplete')
            for participant in participants:
                if 'identity' not in participant:
                    raise Conflict('checkpoint lacks a recorded execution identity; capture a new checkpoint set')
                identifier(participant.get('identity'))
                source = connection.execute('SELECT * FROM jobs WHERE id=?', (participant['job'],)).fetchone()
                if source is None:
                    raise Conflict('source execution lineage is missing')
                if mode == 'rollback' and connection.execute(
                    "SELECT 1 FROM recovery_members m JOIN recovery_sets r ON m.recovery=r.id "
                    "WHERE m.source_job=? AND r.mode='rollback' AND r.state NOT IN ('aborted','failed','completed')",
                    (participant['job'],)).fetchone():
                    raise Conflict('source execution already has an active rollback')
            now, recovery = c.clock(), uuid.uuid4().hex
            connection.execute(
                'INSERT INTO recovery_sets(id,name,request_key,request,checkpoint,manifest_hash,mode,state,created,deadline,updated) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (recovery, label, key, encoded, checkpoint, group['manifest_hash'], mode,
                 'fencing' if mode == 'rollback' else 'staging', now, now + timeout, now))
            for index, participant in enumerate(participants):
                job, run = uuid.uuid4().hex, f'rg-{recovery}-{index}'
                request = dict(snapshot=participant['snapshot'], identity=participant['identity'], run=run,
                               node=participant['node'], recovery=recovery, source_job=participant['job'])
                connection.execute(
                    'INSERT INTO jobs(id,request_key,request,run,state,created,updated) VALUES(?,?,?,?,?,?,?)',
                    (job, 'recovery-' + job, json.dumps(request, sort_keys=True), run, 'held', now, now))
                c._event(connection, job, 'held', 'checkpoint-set ' + checkpoint)
                connection.execute('INSERT INTO recovery_members VALUES(?,?,?,?,?,?)',
                                   (recovery, participant['job'], job, participant['node'],
                                    participant['snapshot'], participant['identity']))
                if mode == 'rollback':
                    self._stop(connection, participant['job'])
            self.advance(connection)
            return self._item(connection, connection.execute('SELECT * FROM recovery_sets WHERE id=?', (recovery,)).fetchone())

    def _stop(self, connection, job):
        c = self.coordinator
        row = connection.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
        if row is None or row['state'] in TERMINAL or row['stop_requested']:
            return
        c.checkpoints.abort_job(connection, job)
        state = 'cancelled' if row['state'] in ('queued', 'held') else 'stopping'
        connection.execute('UPDATE jobs SET state=?,stop_requested=1,updated=? WHERE id=?', (state, c.clock(), job))
        c._event(connection, job, state, 'group recovery fencing')

    def _abort(self, connection, group, error):
        # A commit is a durable release authorization; preserve it even if later
        # execution fails. Cancellation cannot undo already executed side effects.
        connection.execute(
            "UPDATE recovery_sets SET state='stopping',decision=COALESCE(decision,'abort'),error=?,updated=? WHERE id=?",
            (error, self.coordinator.clock(), group['id']))
        # Include jobs whose member row is damaged/missing: the immutable job
        # request also records lineage, and such a job must not keep a live lease.
        for job in connection.execute('SELECT id,request FROM jobs WHERE run GLOB ?', ('rg-' + group['id'] + '-*',)):
            if json.loads(job['request']).get('recovery') == group['id']:
                self._stop(connection, job['id'])

    def advance(self, connection):
        c = self.coordinator
        for group in connection.execute("SELECT * FROM recovery_sets WHERE state NOT IN ('aborted','failed','completed')").fetchall():
            members = connection.execute(
                'SELECT m.*,j.state,j.stop_requested,j.session,j.fence,j.run FROM recovery_members m '
                'LEFT JOIN jobs j ON m.job=j.id WHERE m.recovery=? ORDER BY m.source_job', (group['id'],)).fetchall()
            expected = connection.execute('SELECT request FROM checkpoint_sets WHERE id=?', (group['checkpoint'],)).fetchone()
            if (expected is None or len(members) != len(json.loads(expected['request'])['jobs'])
                    or any(member['state'] is None for member in members)):
                self._abort(connection, group, 'recovery member record is missing; operator reconciliation required')
                continue
            states = [member['state'] for member in members]
            if group['state'] == 'stopping':
                if all(state in TERMINAL for state in states):
                    connection.execute('UPDATE recovery_sets SET state=?,updated=? WHERE id=?',
                                       ('failed' if group['decision'] == 'commit' else 'aborted', c.clock(), group['id']))
                continue
            if group['state'] == 'running' and all(state == 'completed' for state in states):
                connection.execute("UPDATE recovery_sets SET state='completed',updated=? WHERE id=?", (c.clock(), group['id']))
                continue
            if any(state in ('failed', 'cancelled', 'unknown') for state in states) or any(m['stop_requested'] for m in members):
                self._abort(connection, group, 'a recovery member failed, was cancelled, or lost ownership')
                continue
            if group['state'] != 'running' and c.clock() >= group['deadline']:
                self._abort(connection, group, 'group recovery startup deadline expired')
                continue
            if group['state'] in ('preparing', 'releasing', 'running') and any(
                    (node := connection.execute('SELECT capabilities FROM nodes WHERE id=?', (m['node'],)).fetchone()) is None
                    or 'paused-group-restore-v1' not in json.loads(node['capabilities']) for m in members):
                self._abort(connection, group, 'a participant no longer supports paused group restore')
                continue
            if group['state'] == 'fencing':
                sources = [connection.execute('SELECT state FROM jobs WHERE id=?', (m['source_job'],)).fetchone() for m in members]
                if any(row is None or row['state'] not in TERMINAL for row in sources):
                    continue  # unknown ownership is never evidence of a stopped source.
                connection.execute("UPDATE recovery_sets SET state='staging',updated=? WHERE id=?", (c.clock(), group['id']))
            if group['state'] in ('fencing', 'staging'):
                # Reserve the entire placement atomically. No partially scheduled set.
                placements, valid = {}, True
                for member in members:
                    node = connection.execute('SELECT * FROM nodes WHERE id=?', (member['node'],)).fetchone()
                    placements.setdefault(member['node'], []).append(member)
                    if (node is None or not node['enabled'] or node['last_seen'] is None
                            or 'paused-group-restore-v1' not in json.loads(node['capabilities'])
                            or node['last_seen'] <= c.clock() - c.lease_seconds
                            or json.loads(node['catalog']).get(member['snapshot']) != member['identity']):
                        valid = False
                for node_id, selected in placements.items():
                    node = connection.execute('SELECT * FROM nodes WHERE id=?', (node_id,)).fetchone()
                    occupied = connection.execute('SELECT COUNT(*) FROM jobs WHERE node=? AND state IN (?,?,?,?,?)',
                                                  (node_id, *ACTIVE)).fetchone()[0]
                    if node is None or occupied + len(selected) > node['capacity']:
                        valid = False
                if not valid:
                    continue
                for member in members:
                    node = connection.execute('SELECT session FROM nodes WHERE id=?', (member['node'],)).fetchone()
                    connection.execute("UPDATE jobs SET state='assigned',node=?,session=?,fence=?,updated=? WHERE id=?",
                                       (member['node'], node['session'], uuid.uuid4().hex, c.clock(), member['job']))
                    c._event(connection, member['job'], 'assigned', 'group paused restore')
                connection.execute("UPDATE recovery_sets SET state='preparing',updated=? WHERE id=?", (c.clock(), group['id']))
            elif group['state'] == 'preparing' and all(state == 'prepared' for state in states):
                connection.execute("UPDATE recovery_sets SET state='releasing',decision='commit',updated=? WHERE id=?",
                                   (c.clock(), group['id']))
            elif group['state'] == 'releasing' and all(state == 'running' for state in states):
                connection.execute("UPDATE recovery_sets SET state='running',updated=? WHERE id=?", (c.clock(), group['id']))

    def validate_report(self, connection, job, state):
        row = connection.execute('SELECT r.* FROM recovery_sets r JOIN recovery_members m ON r.id=m.recovery WHERE m.job=?',
                                 (job['id'],)).fetchone()
        if state == 'prepared' and row is None:
            raise Conflict('only group recovery jobs may report prepared')
        if row is not None and state in ('running', 'completed') and not job['stop_requested'] and row['decision'] != 'commit':
            raise Conflict('recovery member ran before the global preparation barrier')
        if row is not None and state == 'prepared' and job['state'] == 'running':
            raise Conflict('running recovery member cannot return to prepared')

    def releases(self, connection, node, session):
        return [row[0] for row in connection.execute(
            "SELECT j.id FROM jobs j JOIN recovery_members m ON j.id=m.job JOIN recovery_sets r ON r.id=m.recovery "
            "WHERE j.node=? AND j.session=? AND j.stop_requested=0 AND r.decision='commit' "
            "AND r.state IN ('releasing','running') AND j.state IN ('prepared','running')", (node, session))]

    def _item(self, connection, row):
        result = dict(row)
        result['request'] = json.loads(result['request'])
        result['members'] = []
        for member in connection.execute(
            'SELECT m.*,j.state,j.run,j.fence,j.session,j.error FROM recovery_members m LEFT JOIN jobs j ON m.job=j.id '
            'WHERE m.recovery=? ORDER BY m.source_job', (row['id'],)):
            result['members'].append(dict(member))
        return result

    def get(self, recovery):
        name(recovery)
        with self.coordinator.transaction() as connection:
            self.coordinator._expire(connection)
            row = connection.execute('SELECT * FROM recovery_sets WHERE id=?', (recovery,)).fetchone()
            if row is None:
                raise ValueError('recovery set not found')
            return self._item(connection, row)

    def list(self):
        with self.coordinator.transaction() as connection:
            self.coordinator._expire(connection)
            return [self._item(connection, row) for row in connection.execute('SELECT * FROM recovery_sets ORDER BY created,id')]

    def abort(self, recovery):
        name(recovery)
        with self.coordinator.transaction() as connection:
            row = connection.execute('SELECT * FROM recovery_sets WHERE id=?', (recovery,)).fetchone()
            if row is None:
                raise ValueError('recovery set not found')
            if row['state'] not in ('aborted', 'failed', 'completed'):
                self._abort(connection, row, 'operator requested group cancellation')
