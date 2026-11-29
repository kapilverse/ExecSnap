import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import execsnap
import migration_bundle
import migration_compat


class MigrationTests(unittest.TestCase):
    def test_transfer_retry_and_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, target = root / "source", root / "target"
            with patch.object(execsnap, "ROOT", source):
                images = source / "images"
                images.mkdir(parents=True)
                (images / "inventory.img").write_bytes(b"checkpoint")
                key = execsnap.digest(images)
                (source / "objects").mkdir()
                images.rename(source / "objects" / key)
                execsnap.publish_ref("base", {"object": key})
                execsnap.publish_ref("child", {"object": key, "branched_from": "base"})
                archive = root / "bundle.zip"
                migration_bundle.export_bundle(execsnap, "child", archive)
            with patch.object(execsnap, "ROOT", target):
                self.assertEqual(migration_bundle.import_bundle(execsnap, archive), "child")
                self.assertEqual(migration_bundle.import_bundle(execsnap, archive), "child")
                self.assertTrue(execsnap.audit_store()["ok"])
                self.assertEqual(execsnap.read_ref("child")["branched_from"], "base")

    def test_missing_profile_fails_closed(self):
        with self.assertRaises(ValueError):
            migration_compat.validate_profile(None)
