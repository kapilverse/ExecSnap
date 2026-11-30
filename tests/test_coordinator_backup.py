import sqlite3
from contextlib import closing
import tempfile
from pathlib import Path
import unittest

from coordination import Coordinator
from coordinator_backup import backup


class CoordinatorBackupTests(unittest.TestCase):
    def test_online_backup_preserves_identity_and_committed_jobs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            coordinator = Coordinator(root / 'live.db')
            job = coordinator.submit({'snapshot': 'base', 'identity': 'a'*64, 'run': 'run'}, 'key')
            backup(root / 'live.db', root / 'backup.db')
            restored = Coordinator(root / 'backup.db')
            self.assertEqual(restored.cluster_id(), coordinator.cluster_id())
            self.assertEqual(restored.list_jobs()[0]['id'], job['id'])
            with self.assertRaises(ValueError):
                backup(root / 'live.db', root / 'backup.db')

    def test_invalid_database_is_not_published(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with closing(sqlite3.connect(root / 'bad.db')) as connection:
                connection.execute('CREATE TABLE unrelated(value)')
            with self.assertRaises(sqlite3.Error):
                backup(root / 'bad.db', root / 'backup.db')
            self.assertFalse((root / 'backup.db').exists())
            self.assertFalse(list(root.glob('.execsnap-db-*')))
