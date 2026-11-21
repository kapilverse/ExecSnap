import json
import io
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import execsnap


class WorkspaceTests(unittest.TestCase):
    def test_commit_pins_new_files_and_parent_memory(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp) / "store"):
            source = Path(tmp) / "app"
            source.mkdir()
            (source / "value").write_text("old")
            images = Path(tmp) / "images"
            images.mkdir()
            (images / "inventory.img").write_bytes(b"fixture")
            memory = execsnap.digest(images)
            (execsnap.ROOT / "objects").mkdir(parents=True)
            images.rename(execsnap.ROOT / "objects" / memory)
            execsnap.publish_ref("base", {"object": memory, "files_object": execsnap.capture_files(source)})
            execsnap.workspace(SimpleNamespace(source="base", name="a"))
            value = execsnap.ROOT / "workspaces/a/data/value"
            value.write_text("edited")
            args = SimpleNamespace(name="a", revision="v2")
            execsnap.workspace_commit(args)
            value.write_text("later")
            revision = execsnap.read_ref("v2")
            self.assertEqual(revision["object"], memory)
            self.assertEqual((execsnap.files_object(revision) / "value").read_text(), "edited")
            self.assertEqual((execsnap.files_object(execsnap.read_ref("base")) / "value").read_text(), "old")
            with self.assertRaises(FileExistsError):
                execsnap.workspace_commit(args)

    def test_mutations_are_private_and_duplicate_names_preserve_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(execsnap, "ROOT", root / "store"):
                source = root / "source"
                source.mkdir()
                (source / "value").write_text("base")
                key = execsnap.capture_files(source)
                execsnap.publish_ref("base", {"object": "0" * 64, "files_object": key})
                for name in ("a", "b"):
                    execsnap.workspace(SimpleNamespace(source="base", name=name))
                a = root / "store/workspaces/a/data"
                b = root / "store/workspaces/b/data"
                (a / "value").write_text("branch a")
                (a / "new").write_text("private")
                (a / "empty").mkdir()
                with redirect_stdout(io.StringIO()) as out:
                    execsnap.workspace_diff(SimpleNamespace(name="a"))
                self.assertEqual(json.loads(out.getvalue()), {
                    "workspace": "a", "base": "base", "added": ["empty", "new"],
                    "changed": ["value"], "removed": []})
                (b / "value").unlink()
                with redirect_stdout(io.StringIO()) as out:
                    execsnap.workspace_diff(SimpleNamespace(name="b"))
                self.assertEqual(json.loads(out.getvalue())["removed"], ["value"])
                (b / "value").write_text("base")
                self.assertEqual((b / "value").read_text(), "base")
                self.assertFalse((b / "new").exists())
                base = execsnap.files_object(execsnap.read_ref("base"))
                self.assertEqual((base / "value").read_text(), "base")
                with self.assertRaises(FileExistsError):
                    execsnap.workspace(SimpleNamespace(source="base", name="a"))
                self.assertEqual((a / "value").read_text(), "branch a")
                with self.assertRaises(ValueError):
                    execsnap.workspace(SimpleNamespace(source="base", name="../escape"))
                metadata = json.loads((a.parent / "workspace.json").read_text())
                self.assertFalse(metadata["runtime_attached"])

    def test_attach_pauses_mounts_verifies_and_resumes_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(execsnap, "ROOT", root / "store"):
                source = root / "source"
                source.mkdir()
                (source / "value").write_text("base")
                key = execsnap.capture_files(source)
                execsnap.publish_ref("base", {"object": "0" * 64, "files_object": key,
                                               "files_source": str(source)})
                execsnap.workspace(SimpleNamespace(source="base", name="work"))
                runs = execsnap.ROOT / "runs"
                runs.mkdir()
                (runs / "branch.json").write_text(json.dumps({
                    "workload_pid": 4321, "snapshot": "base",
                    "isolation_mode": "criu-ns-pid-mount"
                }))
                with patch.object(execsnap.sys, "platform", "linux"), patch.object(execsnap.shutil, "which", return_value="found"), patch.object(execsnap, "process_alive", return_value=True), patch.object(execsnap, "command") as command, patch.object(execsnap.os, "kill") as kill, patch.object(execsnap.os, "readlink", side_effect=["branch-ns", "host-ns"]), patch.object(execsnap, "workspace_visible", side_effect=[False, True]):
                    execsnap.attach_workspace(SimpleNamespace(run="branch", workspace="work"))
                self.assertEqual(kill.call_args_list[0].args, (4321, execsnap.SIGSTOP))
                self.assertEqual(kill.call_args_list[-1].args, (4321, execsnap.SIGCONT))
                self.assertEqual(command.call_args_list[0].args[-2:], ("--make-rprivate", "/"))
                self.assertIn("--bind", command.call_args_list[1].args)
                run = json.loads((runs / "branch.json").read_text())
                self.assertEqual(run["workspace"], "work")
                metadata = json.loads((execsnap.ROOT / "workspaces/work/workspace.json").read_text())
                self.assertTrue(metadata["runtime_attached"])
