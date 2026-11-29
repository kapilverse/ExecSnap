import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import backup_store
import distributed_runtime
import execsnap
import restore_backup


class DistributedRuntimeTests(unittest.TestCase):
    def test_release_never_resumes_a_recycled_generation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp)):
            path = Path(tmp) / "journal"
            path.write_text(json.dumps({"proof": {}, "run": "owned", "lease_file": "lease",
                                        "identity": {"start_ticks": 1}, "state": "frozen"}))
            runs = Path(tmp) / "runs"
            runs.mkdir()
            (runs / "owned.json").write_text(json.dumps({"identity": {"start_ticks": 2}}))
            with patch.object(distributed_runtime, "send") as send:
                with self.assertRaisesRegex(ValueError, "generation"):
                    distributed_runtime.release(execsnap, None, path, True)
                send.assert_not_called()

    def test_failed_preflight_without_a_freeze_can_release(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp)):
            path = Path(tmp) / "journal"
            path.write_text(json.dumps({"proof": {}, "run": None, "state": "failed"}))
            with patch.object(distributed_runtime, "send") as send:
                self.assertTrue(distributed_runtime.release(execsnap, None, path, True))
                send.assert_not_called()
            self.assertEqual(json.loads(path.read_text())["state"], "released")

    def test_retention_pin_survives_backup_and_blocks_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "store"
            proof = {"checkpoint": "group", "job": "job", "fence": "generation"}
            with patch.object(execsnap, "ROOT", store):
                images = root / "images"
                images.mkdir()
                (images / "inventory.img").write_bytes(b"fixture")
                key = execsnap.digest(images)
                target = store / "objects" / key
                target.parent.mkdir(parents=True)
                images.rename(target)
                execsnap.publish_ref("member", {"object": key, "distributed_checkpoint": {**proof, "identity": {}}})
                pins = store / "checkpoint_pins"
                pins.mkdir()
                (pins / "member").write_text(json.dumps(proof))
                self.assertTrue(execsnap.audit_store()["ok"])
                with self.assertRaisesRegex(ValueError, "dependent"), contextlib.redirect_stdout(io.StringIO()):
                    execsnap.delete_snapshot(SimpleNamespace(name="member", apply=True))
                archive, recovered = root / "backup", root / "recovered"
                backup_store.create_backup(store, archive)
                restore_backup.restore_backup(archive, recovered)
                with patch.object(execsnap, "ROOT", recovered):
                    self.assertTrue(execsnap.audit_store()["ok"])
                    self.assertEqual(execsnap.snapshot_dependents("member")[0]["kind"], "checkpoint-set")
                (pins / "member").write_text(json.dumps({**proof, "job": "wrong"}))
                self.assertFalse(execsnap.audit_store()["ok"])


    def test_late_capture_cannot_reopen_a_released_barrier(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "journal"
            path.write_text(json.dumps({"state": "released"}))
            with patch.object(distributed_runtime, "runtime") as runtime:
                with self.assertRaisesRegex(ValueError, "no longer active"):
                    distributed_runtime.capture(execsnap, path)
                runtime.assert_not_called()


    def test_uncertain_dump_fences_the_owned_generation_before_release(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp)):
            path = Path(tmp) / "journal"
            identity = {"start_ticks": 1, "boot": "boot"}
            path.write_text(json.dumps({"proof": {}, "run": "owned", "lease_file": "lease",
                                        "snapshot": "pending", "identity": identity, "state": "capturing"}))
            runs = Path(tmp) / "runs"
            runs.mkdir()
            record = {"identity": identity, "workload_pid": 42}
            (runs / "owned.json").write_text(json.dumps(record))
            with patch.object(execsnap, "branch_alive", return_value=True),                     patch.object(distributed_runtime.branch_runtime, "check_lease"),                     patch.object(distributed_runtime.signal, "SIGKILL", 9, create=True),                     patch.object(distributed_runtime, "send") as send:
                released = distributed_runtime.release(execsnap, {"lease_file": "lease"}, path, True)
                self.assertFalse(released)
                send.assert_called_once_with(record, 9)
                self.assertEqual(json.loads(path.read_text())["state"], "capturing")
