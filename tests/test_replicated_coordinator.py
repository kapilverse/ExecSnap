import unittest
import threading
from http.server import ThreadingHTTPServer
from coordinator_api import Client, APIError, make_handler
from coordination import Unauthorized
from replicated_coordinator import ReplicatedCoordinator, Unavailable


class MemoryAuthority:
    def __init__(self):
        self.revision, self.payload = 0, None
        self.available = True

    def read(self):
        if not self.available:
            raise Unavailable('no quorum')
        return self.revision, self.payload

    def publish(self, revision, payload):
        if not self.available or revision != self.revision:
            raise Unavailable('no quorum or stale revision')
        self.revision += 1
        self.payload = payload


class ReplicationTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryAuthority()
        self.first = ReplicatedCoordinator(self.store)
        self.second = ReplicatedCoordinator(self.store)
        with self.first.operation(initialize=True):
            pass

    def submit(self, coordinator, key):
        return coordinator.submit({'snapshot': 'base', 'identity': 'a' * 64,
                                   'run': key}, key)

    def test_stale_replica_cannot_publish(self):
        with self.assertRaises(Unavailable):
            with self.first.operation() as stale:
                self.submit(stale, 'stale')
                with self.second.operation() as current:
                    job = self.submit(current, 'current')
        with self.second.operation() as current:
            self.assertEqual([j['id'] for j in current.list_jobs()], [job['id']])

    def test_quorum_loss_between_read_and_commit_discards_change(self):
        with self.assertRaises(Unavailable):
            with self.first.operation() as current:
                self.submit(current, 'lost')
                self.store.available = False
        self.store.available = True
        with self.second.operation() as current:
            self.assertEqual(current.list_jobs(), [])

    def test_retry_on_another_replica_preserves_identity_and_idempotency(self):
        with self.first.operation() as current:
            job = self.submit(current, 'same')
            identity = current.cluster_id()
        with self.second.operation() as current:
            self.assertEqual(self.submit(current, 'same')['id'], job['id'])
            self.assertEqual(current.cluster_id(), identity)

    def test_missing_authority_never_reinitializes(self):
        self.store.payload = None
        with self.assertRaises(Unavailable), self.first.operation():
            pass

    def test_error_does_not_commit_partial_state(self):
        revision = self.store.revision
        with self.assertRaises(ValueError):
            with self.first.operation() as current:
                self.submit(current, 'partial')
                raise ValueError('abort')
        self.assertEqual(self.store.revision, revision)

    def test_bootstrap_refuses_existing_cluster(self):
        with self.assertRaises(ValueError), self.first.operation(initialize=True):
            pass

    def test_rotation_revokes_old_token_and_does_not_log_secret(self):
        with self.first.operation() as current:
            current.add_node('node', 'a' * 48, 1, {})
            current.rotate_node_token('node', 'b' * 48)
        with self.second.operation() as current:
            with self.assertRaises(Unauthorized):
                current.authenticate('node', 'a' * 48)
            current.authenticate('node', 'b' * 48)
            events = current.history('node-node')
            self.assertEqual(events[-1]['state'], 'credential_rotated')
            self.assertNotIn('b' * 48, str(events))

    def test_unknown_format_fails_closed(self):
        self.store.payload = b'future-format'
        with self.assertRaises(Unavailable), self.first.operation():
            pass

    def test_http_never_acknowledges_failed_commit(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(self.first, 't' * 48))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        client = Client('http://127.0.0.1:' + str(server.server_port), 't' * 48)
        original = self.store.publish
        def reject(*args):
            raise Unavailable('lost quorum at commit')
        self.store.publish = reject
        try:
            with self.assertRaises(APIError) as result:
                client.request('POST', '/v1/jobs', {'request': {
                    'snapshot': 'base', 'identity': 'a' * 64, 'run': 'http'}, 'key': 'http'})
            self.assertEqual(result.exception.status, 503)
            self.store.publish = original
            self.assertEqual(client.request('GET', '/v1/jobs')['jobs'], [])
        finally:
            self.store.publish = original
            server.shutdown()
            server.server_close()
            thread.join()

    def test_checkpoint_barrier_survives_replica_change(self):
        heartbeat = {'session': 'session', 'boot': 'boot',
                     'catalog': {'base': 'a' * 64}, 'reports': []}
        with self.first.operation() as c:
            c.add_node('node', 'n' * 48, 1, {})
            job = self.submit(c, 'barrier')
            assigned = c.heartbeat('node', heartbeat)['jobs'][0]
            heartbeat['reports'] = [{'id': job['id'], 'fence': assigned['fence'], 'state': 'running'}]
            c.heartbeat('node', heartbeat)
            group = c.checkpoints.create('saved', [job['id']], 'saved')
        with self.second.operation() as c:
            self.assertEqual(c.checkpoints.get(group['id'])['state'], 'freezing')
            action = c.heartbeat('node', heartbeat)['checkpoints'][0]
            self.assertEqual(action['fence'], assigned['fence'])
            c.checkpoints.abort(group['id'])
        with self.first.operation() as c:
            self.assertEqual(c.checkpoints.get(group['id'])['state'], 'aborted')
