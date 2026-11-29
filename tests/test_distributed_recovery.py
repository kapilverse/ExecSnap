from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import branch_runtime
from coordination import Coordinator, Conflict


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / 'cluster.db'
        self.now = 1000
        self.c = Coordinator(self.database, clock=lambda: self.now)
        self.sources, self.catalog = {}, {'a': {'base': 'a'*64}, 'b': {'base': 'a'*64}}
        for node in ('a', 'b'):
            self.c.add_node(node, node*48, 2, {})
            job = self.c.submit(dict(snapshot='base', identity='a'*64, run='original-'+node, node=node), node)
            self.sources[node] = job['id']
            self.beat(node)
            self.report(node, job['id'], 'running')
        group = self.c.checkpoints.create('saved', list(self.sources.values()), 'saved')
        commands = {node: self.beat(node)['checkpoints'][0] for node in self.sources}
        for node, command in commands.items():
            self.checkpoint_report(node, command, 'frozen')
        for node, command in commands.items():
            artifact = dict(snapshot=command['snapshot'], object='c'*64, files_object='v2-'+'d'*64, identity='e'*64)
            self.catalog[node][command['snapshot']] = artifact['identity']
            self.checkpoint_report(node, command, 'prepared', artifact=artifact)
        for node, command in commands.items():
            self.checkpoint_report(node, command, 'released')
        self.checkpoint = group['id']

    def beat(self, node, **extra):
        return self.c.heartbeat(node, dict(session=node, boot=node, catalog=self.catalog[node], reports=[],
                                         capabilities=['paused-group-restore-v1'], **extra))

    def checkpoint_report(self, node, command, state, **extra):
        report = {key: command[key] for key in ('checkpoint', 'job', 'fence')}
        return self.beat(node, checkpoint_reports=[dict(report, state=state, **extra)])

    def report(self, node, job, state):
        current = next(row for row in self.c.list_jobs() if row['id'] == job)
        return self.c.heartbeat(node, dict(session=node, boot=node, catalog=self.catalog[node],
                                         capabilities=['paused-group-restore-v1'],
                                         reports=[dict(id=job, fence=current['fence'], state=state)]))

    def create(self, mode='branch', label='copy', **extra):
        return self.c.recoveries.create(self.checkpoint, label, mode, label, **extra)

    def prepare_all(self, group):
        for member in group['members']:
            self.report(member['node'], member['job'], 'prepared')
        return self.c.recoveries.get(group['id'])

    def test_paused_barrier_commit_and_restart(self):
        group = self.create()
        self.assertEqual(group['state'], 'preparing')
        first, second = group['members']
        result = self.report(first['node'], first['job'], 'prepared')
        self.assertEqual(result['release_jobs'], [])
        self.c = Coordinator(self.database, clock=lambda: self.now)
        self.assertIsNone(self.c.recoveries.get(group['id'])['decision'])
        self.report(second['node'], second['job'], 'prepared')
        item = self.c.recoveries.get(group['id'])
        self.assertEqual((item['state'], item['decision']), ('releasing', 'commit'))
        for member in group['members']:
            self.assertIn(member['job'], self.beat(member['node'])['release_jobs'])
            self.report(member['node'], member['job'], 'running')
        self.assertEqual(self.c.recoveries.get(group['id'])['state'], 'running')
        self.assertTrue(all(row['state'] == 'running' for row in self.c.list_jobs()))

    def test_rollback_fences_all_originals_before_any_assignment(self):
        group = self.create('rollback')
        self.assertEqual(group['state'], 'fencing')
        self.assertTrue(all(m['state'] == 'held' and m['fence'] is None for m in group['members']))
        self.report('a', self.sources['a'], 'failed')
        self.assertEqual(self.c.recoveries.get(group['id'])['state'], 'fencing')
        self.report('b', self.sources['b'], 'unknown')
        self.assertEqual(self.c.recoveries.get(group['id'])['state'], 'fencing')
        self.c.fence(self.sources['b'], True)
        item = self.c.recoveries.get(group['id'])
        self.assertEqual(item['state'], 'preparing')
        self.assertTrue(all(m['state'] == 'assigned' for m in item['members']))

    def test_no_partial_assignment_when_one_catalog_missing(self):
        self.catalog['b'] = {'base': 'a'*64}
        self.beat('b')
        item = self.create()
        self.assertEqual(item['state'], 'staging')
        self.assertTrue(all(m['state'] == 'held' for m in item['members']))
        self.assertEqual(self.beat('a')['release_jobs'], [])

    def test_capacity_is_reserved_for_entire_group(self):
        first = self.create(label='first')
        second = self.create(label='second')
        self.assertEqual(first['state'], 'preparing')
        self.assertEqual(second['state'], 'staging')
        self.assertTrue(all(m['state'] == 'held' for m in second['members']))

    def test_partial_restore_failure_cancels_peers_without_release(self):
        group = self.create()
        first, second = group['members']
        self.report(first['node'], first['job'], 'prepared')
        self.report(second['node'], second['job'], 'failed')
        item = self.c.recoveries.get(group['id'])
        self.assertEqual(item['decision'], 'abort')
        self.assertEqual(self.beat(first['node'])['release_jobs'], [])
        self.report(first['node'], first['job'], 'failed')
        self.assertEqual(self.c.recoveries.get(group['id'])['state'], 'aborted')

    def test_deadline_cancels_staged_jobs_and_preserves_sources(self):
        self.c.enable('b', False)
        group = self.create(timeout=5)
        self.now += 6
        self.c.recoveries.get(group['id'])
        item = self.c.recoveries.get(group['id'])
        self.assertEqual(item['state'], 'aborted')
        self.assertTrue(all(m['state'] == 'cancelled' for m in item['members']))
        originals = [row for row in self.c.list_jobs() if row['id'] in self.sources.values()]
        self.assertTrue(all(row['state'] == 'running' for row in originals))

    def test_idempotency_lineage_and_conflicts(self):
        group = self.create()
        self.assertEqual(self.create()['id'], group['id'])
        self.assertEqual(group['manifest_hash'], self.c.checkpoints.get(self.checkpoint)['manifest_hash'])
        self.assertEqual({m['source_job'] for m in group['members']}, set(self.sources.values()))
        self.assertEqual(len({m['run'] for m in group['members']}), 2)
        with self.assertRaises(Conflict):
            self.create('rollback')
        with self.assertRaises(Conflict):
            self.c.recoveries.create(self.checkpoint, 'copy', 'branch', 'different-key')

    def test_concurrent_idempotent_creation(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: self.create(), range(4)))
        self.assertEqual(len({result['id'] for result in results}), 1)
        self.assertEqual(len(self.c.list_jobs()), 4)

    def test_early_running_and_foreign_prepared_are_rejected(self):
        group = self.create()
        member = group['members'][0]
        with self.assertRaises(Conflict):
            self.report(member['node'], member['job'], 'running')
        with self.assertRaises(Conflict):
            self.report('a', self.sources['a'], 'prepared')

    def test_group_cancellation_keeps_committed_decision_and_waits_for_stops(self):
        group = self.prepare_all(self.create())
        self.c.recoveries.abort(group['id'])
        item = self.c.recoveries.get(group['id'])
        self.assertEqual((item['state'], item['decision']), ('stopping', 'commit'))
        for member in item['members']:
            self.assertEqual(self.beat(member['node'])['release_jobs'], [])
            self.report(member['node'], member['job'], 'failed')
        self.assertEqual(self.c.recoveries.get(group['id'])['state'], 'failed')

    def test_lost_prepared_node_never_releases_and_keeps_ownership(self):
        group = self.create()
        self.report(group['members'][0]['node'], group['members'][0]['job'], 'prepared')
        self.now += 21
        item = self.c.recoveries.get(group['id'])
        self.assertEqual(item['decision'], 'abort')
        self.assertEqual(item['state'], 'stopping')
        self.assertTrue(all(m['fence'] for m in item['members']))

    def test_legacy_manifest_without_execution_identity_fails_closed(self):
        with self.c.transaction() as connection:
            row = connection.execute('SELECT manifest FROM checkpoint_sets WHERE id=?', (self.checkpoint,)).fetchone()
            manifest = json.loads(row[0])
            manifest['participants'][0].pop('identity')
            connection.execute('UPDATE checkpoint_sets SET manifest=? WHERE id=?', (json.dumps(manifest), self.checkpoint))
        with self.assertRaises(ValueError):
            self.create()
        self.assertEqual(len(self.c.list_jobs()), 2)

    def test_duplicate_rollback_is_rejected(self):
        self.create('rollback')
        with self.assertRaises(Conflict):
            self.create('rollback', label='other')

    def test_agents_without_paused_restore_capability_never_receive_group_jobs(self):
        group = self.create()
        response = self.c.heartbeat('b', dict(session='b', boot='b', catalog=self.catalog['b'], reports=[]))
        self.assertFalse(any(j['request'].get('recovery') for j in response['jobs']))
        self.assertEqual(response['release_jobs'], [])
        self.assertEqual(self.c.recoveries.get(group['id'])['decision'], 'abort')

    def test_rollback_request_failure_rolls_back_source_cancellation_and_members(self):
        real_event = self.c._event
        held = 0
        def fail(connection, job, state, detail=None):
            nonlocal held
            if state == 'held':
                held += 1
                if held == 2:
                    raise RuntimeError('injected transaction failure')
            real_event(connection, job, state, detail)
        with patch.object(self.c, '_event', fail), self.assertRaises(RuntimeError):
            self.create('rollback')
        self.assertEqual(self.c.recoveries.list(), [])
        self.assertTrue(all(row['state']=='running' and not row['stop_requested'] for row in self.c.list_jobs()))

    def test_missing_member_never_authorizes_partial_release(self):
        group = self.create()
        with self.c.transaction() as connection:
            connection.execute('DELETE FROM recovery_members WHERE job=?', (group['members'][0]['job'],))
        item = self.c.recoveries.get(group['id'])
        self.assertEqual(item['decision'], 'abort')
        self.assertEqual(self.beat('b')['release_jobs'], [])
        self.assertTrue(all(j['stop_requested'] for j in self.c.list_jobs() if j['request'].get('recovery')==group['id']))

    def test_http_cli_recovery_roundtrip_and_node_token_scope(self):
        import os
        import subprocess
        import sys
        import threading
        from http.server import ThreadingHTTPServer
        from coordinator_api import Client, APIError, make_handler
        root = self.database.parent
        token = root / 'admin.token'
        token.write_text('z'*48)
        token.chmod(0o600)
        server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(self.c, 'z'*48))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = 'http://127.0.0.1:' + str(server.server_port)
            def cli(action, *arguments):
                result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'execsnap.py'),
                                         action, *arguments, '--url', url, '--token-file', str(token)],
                                        env=dict(os.environ, EXECSNAP_STORE=str(root/'admin-store')),
                                        capture_output=True, text=True, check=True, timeout=20)
                return json.loads(result.stdout)
            created = cli('cluster-branch', self.checkpoint, 'cli-copy')
            self.assertEqual(cli('cluster-branch', self.checkpoint, 'cli-copy')['id'], created['id'])
            self.assertEqual(cli('cluster-recovery-status', created['id'])['checkpoint'], self.checkpoint)
            self.assertEqual(len(cli('cluster-recoveries')['recoveries']), 1)
            cli('cluster-recovery-cancel', created['id'])
            self.assertEqual(cli('cluster-recovery-status', created['id'])['decision'], 'abort')
            rolled = cli('cluster-rollback', self.checkpoint, 'cli-rollback')
            self.assertEqual(rolled['mode'], 'rollback')
            with self.assertRaises(APIError) as error:
                Client(url, 'a'*48).request('GET', '/v1/recoveries')
            self.assertEqual(error.exception.status, 401)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


class ReleaseGateTests(unittest.TestCase):
    def test_missing_gate_waits_then_accepts_only_matching_generation(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'release'
            def publish(_):
                path.write_text(json.dumps({'token': 'current'}))
            with patch.object(branch_runtime, 'check_lease') as lease, patch.object(branch_runtime.time, 'sleep', publish):
                branch_runtime.await_release(path, 'current', 'lease')
                self.assertEqual(lease.call_count, 2)
                with self.assertRaises(ValueError):
                    branch_runtime.await_release(path, 'stale', 'lease')

    def test_expired_lease_and_missing_ownership_never_release(self):
        with self.assertRaises(ValueError):
            branch_runtime.await_release('gate', 'token', None)
        with patch.object(branch_runtime, 'check_lease', side_effect=RuntimeError('expired')):
            with self.assertRaises(RuntimeError):
                branch_runtime.await_release('gate', 'token', 'lease')
