import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import execsnap


class WorkspaceTests(unittest.TestCase):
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
