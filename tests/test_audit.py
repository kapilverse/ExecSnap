import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import backup_store
import execsnap
import restore_backup


class AuditTests(unittest.TestCase):
    def test_history_errors_block_backup_and_valid_history_round_trips(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = root / "store"
            images = root / "images"
            images.mkdir()
            (images / "inventory.img").write_bytes(b"valid checkpoint")
            key = execsnap.digest(images)
            (store / "objects").mkdir(parents=True)
            images.rename(store / "objects" / key)
            archive = root / "backup.tar.gz"
            with patch.object(execsnap, "ROOT", store):
                execsnap.publish_ref("child", {"object": key, "branched_from": "base"})
                for parent in ("absent", "base", "child", ["invalid"]):
                    with self.subTest(parent=parent):
                        base = store / "refs" / "base"
                        base.write_text(json.dumps({"object": key, "branched_from": parent}))
                        audit = execsnap.audit_store()
                        self.assertFalse(audit["ok"])
                        self.assertEqual(audit["references"], {"base": key, "child": key})
                        error, = audit["errors"]
                        self.assertEqual(error["reference"], "base")
                        if parent == "absent":
                            self.assertIn("absent", error["error"])
                        with self.assertRaisesRegex(RuntimeError, "fsck"):
                            backup_store.create_backup(store, archive)
                        self.assertFalse(archive.exists())
                base.write_text(json.dumps({"object": key}))
                execsnap.publish_ref("sibling", {"object": key, "branched_from": "base"})
                backup_store.create_backup(store, archive)
            recovered = root / "recovered"
            restore_backup.restore_backup(archive, recovered)
            with patch.object(execsnap, "ROOT", recovered):
                self.assertTrue(execsnap.audit_store()["ok"])
                self.assertEqual(execsnap.read_ref("child")["branched_from"], "base")

    def test_collects_multiple_failures(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary)):
            root = Path(temporary)
            refs = root / "refs"
            refs.mkdir()
            (refs / "bad").write_text("not json")
            (refs / "missing").write_text(json.dumps({"object": "a" * 64}))
            obj = root / "objects" / ("b" * 64)
            obj.mkdir(parents=True)
            (obj / "image").write_bytes(b"corrupt")
            report = execsnap.audit_store()
            self.assertFalse(report["ok"])
            self.assertEqual(len(report["errors"]), 3)
            self.assertEqual(report["unreferenced_objects"], ["b" * 64])

    def test_valid_unreferenced_object_is_retained(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary)):
            root = Path(temporary)
            obj = root / "staged"
            obj.mkdir()
            (obj / "image").write_bytes(b"valid")
            key = execsnap.digest(obj)
            (root / "objects").mkdir()
            target = root / "objects" / key
            obj.rename(target)
            report = execsnap.audit_store()
            self.assertTrue(report["ok"])
            self.assertEqual(report["unreferenced_objects"], [key])
            self.assertTrue(target.exists())
