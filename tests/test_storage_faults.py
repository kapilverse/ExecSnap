import errno
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import execsnap


class StorageFaultTests(unittest.TestCase):
    def test_repeated_full_disk_and_io_failures_preserve_acknowledged_ref(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, 'ROOT', Path(temporary)):
            execsnap.publish_ref('committed', {'object': 'a' * 64})
            original = execsnap.snapshot_path('committed').read_bytes()
            for number in range(100):
                code = errno.ENOSPC if number % 2 else errno.EIO
                with patch.object(execsnap.os, 'fsync', side_effect=OSError(code, 'injected storage failure')):
                    with self.assertRaises(OSError):
                        execsnap.publish_ref(f'failed-{number}', {'object': 'b' * 64})
                self.assertFalse(execsnap.snapshot_path(f'failed-{number}').exists())
                self.assertEqual(execsnap.snapshot_path('committed').read_bytes(), original)
                self.assertEqual(list((Path(temporary) / 'staging').iterdir()), [])
            execsnap.publish_ref('recovered', {'object': 'a' * 64})
            self.assertEqual(execsnap.read_ref('recovered')['object'], 'a' * 64)
