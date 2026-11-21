import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import execsnap


class FileSnapshotTests(unittest.TestCase):
    def test_capture_checkout_diff_and_corruption(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary) / "store"):
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "value").write_text("first")
            first = execsnap.capture_files(source)
            (source / "value").write_text("second")
            (source / "added").write_text("new")
            second = execsnap.capture_files(source)
            images = execsnap.ROOT / "objects"
            images.mkdir()
            (images / "image").mkdir()
            (images / "image" / "inventory.img").write_text("img")
            image = execsnap.digest(images / "image")
            (images / "image").rename(images / image)
            execsnap.publish_ref("a", {"object": image, "files_object": first})
            execsnap.publish_ref("b", {"object": image, "files_object": second})
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                execsnap.diff(SimpleNamespace(left="a", right="b"))
            self.assertEqual(json.loads(output.getvalue())["filesystem"],
                             {"added": ["added"], "removed": [], "changed": ["value"]})
            with contextlib.redirect_stdout(io.StringIO()):
                execsnap.checkout(SimpleNamespace(name="a", destination=str(root / "out")))
            self.assertEqual((root / "out" / "value").read_text(), "first")
            with self.assertRaises(FileExistsError):
                execsnap.checkout(SimpleNamespace(name="a", destination=str(root / "out")))
            self.assertTrue(execsnap.audit_store()["ok"])
            (execsnap.ROOT / "files" / first / "value").write_text("tampered")
            with self.assertRaisesRegex(ValueError, "integrity"):
                execsnap.files_object(execsnap.read_ref("a"))
            self.assertFalse(execsnap.audit_store()["ok"])

    def test_store_cannot_be_captured(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary) / "store"):
            execsnap.ROOT.mkdir()
            with self.assertRaises(ValueError):
                execsnap.capture_files(Path(temporary))

    def test_empty_directory_and_mode_change_affect_identity(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary) / "store"):
            source = Path(temporary) / "data"
            source.mkdir()
            first = execsnap.capture_files(source)
            (source / "empty").mkdir()
            second = execsnap.capture_files(source)
            self.assertNotEqual(first, second)
            self.assertTrue(second.startswith("v2-"))
            (execsnap.ROOT / "files" / second / "empty").rmdir()
            with self.assertRaisesRegex(ValueError, "integrity"):
                execsnap.files_object({"files_object": second})

    def test_legacy_file_key_remains_readable(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary) / "store"):
            folder = execsnap.ROOT / "files" / "staged"
            folder.mkdir(parents=True)
            (folder / "legacy").write_text("data")
            key = execsnap.digest(folder)
            folder.rename(folder.parent / key)
            self.assertEqual(execsnap.files_object({"files_object": key}), folder.parent / key)

    def test_checkpoint_captures_files_and_rejects_bad_source_without_ref(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary) / "store"):
            root = Path(temporary)
            source = root / "data"
            source.mkdir()
            (source / "value.txt").write_text("before")

            def dump(*arguments):
                images = Path(arguments[arguments.index("-D") + 1])
                (images / "inventory.img").write_bytes(b"inventory")

            with patch.object(execsnap.sys, "platform", "linux"), patch.object(execsnap.shutil, "which", return_value="criu"), patch.object(execsnap, "command", side_effect=dump), contextlib.redirect_stdout(io.StringIO()):
                execsnap.checkpoint(SimpleNamespace(pid=42, name="base", files=str(source)))
                with self.assertRaises(FileNotFoundError):
                    execsnap.checkpoint(SimpleNamespace(pid=42, name="failed", files=str(root / "absent")))
            self.assertFalse(execsnap.snapshot_path("failed").exists())
            data = execsnap.read_ref("base")
            self.assertEqual((execsnap.files_object(data) / "value.txt").read_text(), "before")
            self.assertTrue(execsnap.audit_store()["ok"])
