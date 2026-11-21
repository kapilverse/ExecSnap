import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

import execsnap


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.previous = execsnap.ROOT
        execsnap.ROOT = Path(self.tmp.name)

    def tearDown(self):
        execsnap.ROOT = self.previous
        self.tmp.cleanup()

    def test_branch_and_integrity(self):
        source = execsnap.ROOT / "source"
        source.mkdir()
        (source / "memory.img").write_bytes(b"state")
        key = execsnap.digest(source)
        objects = execsnap.ROOT / "objects"
        objects.mkdir()
        source.rename(objects / key)
        refs = execsnap.ROOT / "refs"
        refs.mkdir()
        (refs / "base").write_text(json.dumps({"object": key, "pid": 1}))
        with contextlib.redirect_stdout(io.StringIO()):
            execsnap.branch(SimpleNamespace(source="base", name="branch"))
            execsnap.verify(SimpleNamespace(name="branch"))
        self.assertEqual(execsnap.read_ref("branch")["object"], key)
        (objects / key / "memory.img").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "integrity"):
            execsnap.verify(SimpleNamespace(name="branch"))

    def test_invalid_names_and_references(self):
        with self.assertRaises(ValueError):
            execsnap.snapshot_path("../escape")
        refs = execsnap.ROOT / "refs"
        refs.mkdir()
        (refs / "bad").write_text(json.dumps({"object": "../escape"}))
        with self.assertRaises(ValueError):
            execsnap.read_ref("bad")


if __name__ == "__main__":
    unittest.main()
