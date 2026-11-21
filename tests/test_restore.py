import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import execsnap


class RestoreTests(unittest.TestCase):
    def test_restore_writes_do_not_modify_original(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary)):
            root = Path(temporary)
            images = root / "original"
            images.mkdir()
            (images / "memory.img").write_bytes(b"memory")
            key = execsnap.digest(images)
            (root / "objects").mkdir()
            obj = root / "objects" / key
            images.rename(obj)
            (root / "refs").mkdir()
            (root / "refs" / "base").write_text(json.dumps({"object": key}))
            def fake_criu(*args):
                target = Path(args[args.index("-D") + 1])
                self.assertNotEqual(target, obj)
                (target / "memory.img").write_bytes(b"modified by backend")
            with patch.object(execsnap.sys, "platform", "linux"), patch.object(execsnap, "command", side_effect=fake_criu), contextlib.redirect_stdout(io.StringIO()):
                execsnap.restore(SimpleNamespace(name="base"))
                execsnap.verify(SimpleNamespace(name="base"))
            self.assertEqual(execsnap.digest(obj), key)

    def test_malformed_reference_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary)):
            refs = Path(temporary) / "refs"
            refs.mkdir()
            for value in (None, [], {}, {"object": 123}):
                (refs / "bad").write_text(json.dumps(value))
                with self.assertRaises(ValueError):
                    execsnap.read_ref("bad")

    def test_sandbox_restore_uses_criu_ns_and_returns_pid(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary)):
            root = Path(temporary)
            images = root / "source"
            images.mkdir()
            (images / "memory.img").write_bytes(b"memory")
            key = execsnap.digest(images)
            (root / "objects").mkdir()
            images.rename(root / "objects" / key)
            (root / "refs").mkdir()
            (root / "refs" / "base").write_text(json.dumps({"object": key}))
            def fake_criu(*args):
                self.assertEqual(args[0], "/usr/sbin/criu-ns")
                work = Path(args[args.index("-W") + 1])
                (work / "pid").write_text("5555\n")
            with patch.object(execsnap.sys, "platform", "linux"), patch.object(execsnap.shutil, "which", side_effect=lambda name: "/usr/sbin/criu-ns" if name == "criu-ns" else None), patch.object(execsnap, "command", side_effect=fake_criu), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(execsnap.restore(SimpleNamespace(name="base", sandbox=True)), 5555)
