import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import execsnap


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.change = patch.object(execsnap, "ROOT", self.root)
        self.change.start()

    def tearDown(self):
        self.change.stop()
        self.temp.cleanup()

    def test_duplicate_publish_preserves_original(self):
        execsnap.publish_ref("base", {"object": "a" * 64})
        with self.assertRaises(FileExistsError):
            execsnap.publish_ref("base", {"object": "b" * 64})
        self.assertEqual(execsnap.read_ref("base")["object"], "a" * 64)
        self.assertEqual(list((self.root / "staging").iterdir()), [])

    def test_failed_dump_publishes_nothing(self):
        with patch.object(execsnap.sys, "platform", "linux"), patch.object(execsnap.shutil, "which", return_value="criu"), patch.object(execsnap, "command", side_effect=subprocess.CalledProcessError(1, "criu")):
            with self.assertRaises(subprocess.CalledProcessError):
                execsnap.checkpoint(SimpleNamespace(pid=42, name="failed"))
        self.assertFalse(execsnap.snapshot_path("failed").exists())
        self.assertEqual(list((self.root / "staging").iterdir()), [])

    def test_diff_reports_file_changes(self):
        for name, files in (("left", {"same": b"s", "changed": b"a", "gone": b"g"}), ("right", {"same": b"s", "changed": b"b", "new": b"n"})):
            folder = self.root / name
            folder.mkdir()
            for filename, content in files.items():
                (folder / filename).write_bytes(content)
            key = execsnap.digest(folder)
            (self.root / "objects").mkdir(exist_ok=True)
            folder.rename(self.root / "objects" / key)
            execsnap.publish_ref(name, {"object": key})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            execsnap.diff(SimpleNamespace(left="left", right="right"))
        result = json.loads(output.getvalue())
        self.assertEqual(result["added"], ["new"])
        self.assertEqual(result["removed"], ["gone"])
        self.assertEqual(result["changed"], ["changed"])

    def test_successful_backend_without_images_is_rejected(self):
        with patch.object(execsnap.sys, "platform", "linux"), patch.object(execsnap.shutil, "which", return_value="criu"), patch.object(execsnap, "command"):
            with self.assertRaisesRegex(ValueError, "inventory.img"):
                execsnap.checkpoint(SimpleNamespace(pid=42, name="empty"))
        self.assertFalse(execsnap.snapshot_path("empty").exists())

    def test_corrupt_existing_object_is_not_reused(self):
        def fake_dump(*args):
            folder = Path(args[args.index("-D") + 1])
            (folder / "inventory.img").write_bytes(b"inventory")
            key = execsnap.digest(folder)
            corrupt = self.root / "objects" / key
            corrupt.mkdir(parents=True)
            (corrupt / "inventory.img").write_bytes(b"corrupted")
        with patch.object(execsnap.sys, "platform", "linux"), patch.object(execsnap.shutil, "which", return_value="criu"), patch.object(execsnap, "command", side_effect=fake_dump):
            with self.assertRaisesRegex(ValueError, "existing snapshot object is corrupt"):
                execsnap.checkpoint(SimpleNamespace(pid=42, name="corrupt"))
        self.assertFalse(execsnap.snapshot_path("corrupt").exists())

    def test_missing_directory_has_no_digest(self):
        with self.assertRaises(ValueError):
            execsnap.digest(self.root / "missing")
