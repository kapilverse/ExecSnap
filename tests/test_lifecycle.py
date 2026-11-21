import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

import execsnap


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous = execsnap.ROOT
        execsnap.ROOT = Path(self.temp.name)
        self.objects = execsnap.ROOT / "objects"; self.objects.mkdir()
        self.refs = execsnap.ROOT / "refs"; self.refs.mkdir()

    def tearDown(self):
        execsnap.ROOT = self.previous
        self.temp.cleanup()

    def snapshot(self, name, contents, **metadata):
        source = execsnap.ROOT / ("source-" + name); source.mkdir()
        (source / "inventory.img").write_bytes(contents)
        key = execsnap.digest(source); source.rename(self.objects / key)
        (self.refs / name).write_text(json.dumps({"object": key, **metadata}))
        return key

    def test_delete_is_dry_run_then_removes_leaf_reference(self):
        self.snapshot("leaf", b"state")
        with contextlib.redirect_stdout(io.StringIO()):
            execsnap.delete_snapshot(SimpleNamespace(name="leaf", apply=False))
        self.assertTrue((self.refs / "leaf").exists())
        with contextlib.redirect_stdout(io.StringIO()):
            execsnap.delete_snapshot(SimpleNamespace(name="leaf", apply=True))
        self.assertFalse((self.refs / "leaf").exists())

    def test_delete_refuses_parent_with_child_snapshot(self):
        self.snapshot("base", b"base")
        self.snapshot("child", b"child", branched_from="base")
        with self.assertRaisesRegex(ValueError, "dependent"):
            with contextlib.redirect_stdout(io.StringIO()):
                execsnap.delete_snapshot(SimpleNamespace(name="base", apply=True))
        self.assertTrue((self.refs / "base").exists())

    def test_gc_only_deletes_after_explicit_apply(self):
        key = self.snapshot("base", b"referenced")
        orphan = execsnap.ROOT / "orphan"; orphan.mkdir(); (orphan / "inventory.img").write_bytes(b"orphan")
        orphan_key = execsnap.digest(orphan); orphan.rename(self.objects / orphan_key)
        with contextlib.redirect_stdout(io.StringIO()):
            execsnap.garbage_collect(SimpleNamespace(apply=False))
        self.assertTrue((self.objects / orphan_key).exists())
        with contextlib.redirect_stdout(io.StringIO()):
            execsnap.garbage_collect(SimpleNamespace(apply=True))
        self.assertTrue((self.objects / key).exists())
        self.assertFalse((self.objects / orphan_key).exists())


if __name__ == "__main__":
    unittest.main()
