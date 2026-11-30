import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import execsnap


class IndependentBranchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = root / "store"
        self.store.mkdir()
        setting = patch.object(execsnap, "ROOT", self.store)
        setting.start()
        self.addCleanup(setting.stop)
        self.app = root / "data"
        self.app.mkdir()
        (self.app / "mode").write_text("base")
        images = root / "images"
        images.mkdir()
        (images / "inventory.img").write_bytes(b"fixture")
        key = execsnap.digest(images)
        (self.store / "objects").mkdir()
        images.rename(self.store / "objects" / key)
        self.base = {"object": key, "files_object": execsnap.capture_files(self.app),
                     "files_source": str(self.app)}
        execsnap.publish_ref("base", self.base)
        self.args = SimpleNamespace(source="base", name="a")

    def test_fork_old_ref_and_competing_name(self):
        execsnap.fork_execution(self.args)
        with self.assertRaises(FileExistsError):
            execsnap.fork_execution(self.args)
        ref = execsnap.read_ref("a")
        self.assertEqual(ref["branched_from"], "base")
        self.assertEqual(ref["files_object"], self.base["files_object"])
        self.assertEqual(execsnap.read_ref("base"), self.base)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            execsnap.status(None)
        self.assertEqual(json.loads(output.getvalue())[0]["state"], "ready")

    def test_memory_only_and_corrupt_sources_publish_nothing(self):
        execsnap.publish_ref("memory", {"object": self.base["object"]})
        with self.assertRaisesRegex(ValueError, "captured files"):
            execsnap.fork_execution(SimpleNamespace(source="memory", name="a"))
        (self.store / "objects" / self.base["object"] / "inventory.img").write_text("bad")
        with self.assertRaisesRegex(ValueError, "corrupt"):
            execsnap.fork_execution(self.args)
        self.assertFalse(execsnap.snapshot_path("a").exists())

    def test_legacy_branch_stays_metadata_only(self):
        execsnap.fork_execution(self.args)
        with contextlib.redirect_stdout(io.StringIO()):
            execsnap.branch(SimpleNamespace(source="a", name="legacy"))
        with self.assertRaisesRegex(ValueError, "fork"):
            execsnap.start_execution(SimpleNamespace(name="legacy"))

    def test_pid_reuse_never_signals_replacement(self):
        record = {"workload_pid": 2222, "identity": {"start_ticks": 1}, "state": "running",
                  "isolation_mode": "independent"}
        path = self.store / "runs/a.json"
        path.parent.mkdir()
        execsnap.write_runtime(path, record, exclusive=True)
        with patch.object(execsnap.sys, "platform", "linux"), \
                patch.object(execsnap.branch_runtime, "identity", return_value={"start_ticks": 2}), \
                patch.object(execsnap.os, "pidfd_open", create=True) as open_fd:
            execsnap.stop_run(self.args)
            open_fd.assert_not_called()
            with contextlib.redirect_stdout(io.StringIO()) as output:
                execsnap.status(None)
            self.assertEqual(json.loads(output.getvalue())[0]["state"], "stopped")

    def test_runtime_reservation_preserves_winner(self):
        path = self.store / "a.json"
        execsnap.write_runtime(path, {"state": "starting"}, exclusive=True)
        with self.assertRaises(FileExistsError):
            execsnap.write_runtime(path, {"state": "failed"}, exclusive=True)
        self.assertEqual(json.loads(path.read_text()), {"state": "starting"})
