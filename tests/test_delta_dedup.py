import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile
from unittest.mock import patch
from types import SimpleNamespace

import execsnap
import incremental


class DeltaDedupTests(unittest.TestCase):
    def test_duplicate_payloads_are_stored_once_and_expand_independently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent, child, expanded = [root / name for name in ("parent", "child", "expanded")]
            for folder in (parent, child, expanded):
                folder.mkdir()
            for name in ("first", "second"):
                (child / name).write_bytes(b"x" * 65536)
            archive = root / "delta.zip"
            incremental.write_delta(archive, {"files": (parent, child)}, {})
            with zipfile.ZipFile(archive) as source:
                payload = [i for i in source.infolist() if i.filename.startswith("blocks/")]
                self.assertEqual(len(payload), 1)
                incremental.expand_delta(source, 3, {"files": (parent, expanded)})
            (expanded / "first").write_bytes(b"local")
            self.assertEqual((expanded / "second").read_bytes(), b"x" * 65536)

    def test_v2_archive_remains_readable(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as output:
            output.writestr("pack", b"hello")
        with zipfile.ZipFile(stream) as source:
            target = io.BytesIO()
            incremental.apply_patches(source, target, 5, [["pack", [[0, 5]]]], 2)
            self.assertEqual(target.getvalue(), b"hello")

    def test_wrong_block_hash_is_rejected(self):
        stream = io.BytesIO()
        member = "blocks/" + "0" * 64
        with zipfile.ZipFile(stream, "w") as output:
            output.writestr(member, b"changed")
        with zipfile.ZipFile(stream) as source:
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                incremental.apply_patches(source, io.BytesIO(), 7, [[member, [[0, 7]]]], 3)

    def test_failed_verification_publishes_no_delta(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp)):
            def broken(path, *args):
                path.write_bytes(b"incomplete")
                return 0, 0
            with patch.object(execsnap, "write_checkpoint_archive", side_effect=broken):
                with self.assertRaises(ValueError):
                    execsnap.save_delta("bad", "base", None, None, {})
            self.assertFalse(execsnap.delta_path("bad").exists())

    def test_parent_requires_frozen_files_before_dump(self):
        with patch.object(execsnap.sys, "platform", "linux"), patch.object(execsnap.shutil, "which", return_value="criu"), patch.object(execsnap, "command") as command:
            with self.assertRaisesRegex(ValueError, "--branch-files"):
                execsnap.checkpoint(SimpleNamespace(pid=123, name="next", parent="base"))
            command.assert_not_called()
