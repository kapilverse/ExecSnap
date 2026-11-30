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

    def test_delete_preserves_workspaces_and_their_base_reference(self):
        with tempfile.TemporaryDirectory() as source:
            (Path(source) / "value").write_text("original")
            files = execsnap.capture_files(source)
        self.snapshot("base", b"memory", files_object=files)
        execsnap.publish_ref("other", execsnap.read_ref("base"))
        with contextlib.redirect_stdout(io.StringIO()):
            for workspace in ("left", "right"):
                execsnap.workspace(SimpleNamespace(source="base", name=workspace))
            execsnap.delete_snapshot(SimpleNamespace(name="other", apply=True))
        self.assertFalse((self.refs / "other").exists())
        for apply in (False, True):
            with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaisesRegex(ValueError, "dependent"):
                execsnap.delete_snapshot(SimpleNamespace(name="base", apply=apply))
            plan = json.loads(out.getvalue())
            self.assertFalse(plan["deleted"])
            self.assertEqual(plan["dependent_count"], 2)
            self.assertEqual(plan["dependents"], [{"kind": "workspace", "name": "left"},
                                                 {"kind": "workspace", "name": "right"}])
        (execsnap.ROOT / "workspaces/left/data/value").write_text("edited")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            execsnap.workspace_diff(SimpleNamespace(name="left"))
        self.assertEqual(json.loads(out.getvalue())["changed"], ["value"])
        with contextlib.redirect_stdout(io.StringIO()):
            execsnap.workspace_commit(SimpleNamespace(name="left", revision="revision"))
        revision = execsnap.read_ref("revision")
        self.assertEqual(revision["branched_from"], "base")
        self.assertEqual((execsnap.files_object(revision) / "value").read_text(), "edited")

    def test_unreadable_workspace_metadata_blocks_deletion(self):
        self.snapshot("base", b"memory")
        workspace = execsnap.ROOT / "workspaces" / "work"
        workspace.mkdir(parents=True)
        for metadata in (None, "{", "{}"):
            with self.subTest(metadata=metadata):
                if metadata is not None:
                    (workspace / "workspace.json").write_text(metadata)
                with self.assertRaisesRegex(ValueError, "work"):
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
