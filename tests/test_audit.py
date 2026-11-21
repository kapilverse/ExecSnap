import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import execsnap


class AuditTests(unittest.TestCase):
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
