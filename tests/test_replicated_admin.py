from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from coordination import Coordinator
from replicated_admin import import_database, export_database
from replicated_coordinator import ReplicatedCoordinator, load_etcd_token, Unavailable
from test_replicated_coordinator import MemoryAuthority


class MigrationTests(unittest.TestCase):
    def test_etcd_token_rotation_and_malformed_token_rejection(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/'token'
            path.write_text('simple-token.123')
            path.chmod(0o600)
            self.assertEqual(load_etcd_token(path), 'simple-token.123')
            path.write_text('rotated-token.456')
            self.assertEqual(load_etcd_token(path), 'rotated-token.456')
            path.write_text('bad\r\nInjected: header')
            with self.assertRaises(Unavailable):
                load_etcd_token(path)
    def test_offline_migration_and_backup_restore_preserve_identity_and_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            c = Coordinator(root/'source.db')
            request = {'snapshot': 'base', 'identity': 'a'*64, 'run': 'job'}
            original = c.submit(request, 'key')
            store = MemoryAuthority()
            self.assertEqual(import_database(store, root/'source.db'), c.cluster_id())
            with ReplicatedCoordinator(store).operation() as migrated:
                self.assertEqual(migrated.submit(request, 'key')['id'], original['id'])
            export_database(store, root/'backup.db')
            restored = MemoryAuthority()
            import_database(restored, root/'backup.db')
            with ReplicatedCoordinator(restored).operation() as recovered:
                self.assertEqual(recovered.cluster_id(), c.cluster_id())
                self.assertEqual(recovered.submit(request, 'key')['id'], original['id'])
            with self.assertRaises(ValueError):
                import_database(restored, root/'backup.db')
            with self.assertRaises(ValueError):
                export_database(store, root/'backup.db')

    def test_active_ownership_blocks_import_without_modifying_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/'source.db'
            c = Coordinator(path)
            c.add_node('node', 'n'*48, 1, {})
            c.submit({'snapshot':'base','identity':'a'*64,'run':'job'}, 'key')
            c.heartbeat('node', {'session':'session','boot':'boot','catalog':{'base':'a'*64},'reports':[]})
            store = MemoryAuthority()
            with self.assertRaisesRegex(ValueError, 'unresolved'):
                import_database(store, path)
            self.assertIsNone(store.payload)
            self.assertEqual(c.list_jobs()[0]['state'], 'assigned')
