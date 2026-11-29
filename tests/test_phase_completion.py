import contextlib
import io
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import backup_store
import execsnap
import migration_bundle
import migration_cli
import migration_compat
import restore_backup


class SharedBlockTests(unittest.TestCase):
    def test_shared_payload_lifecycle_and_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "store"
            with patch.object(execsnap, "ROOT", store):
                images, files = root / "images", root / "files"
                images.mkdir()
                files.mkdir()
                (images / "inventory.img").write_bytes(b"checkpoint")
                key = execsnap.digest(images)
                shutil.copytree(images, store / "objects" / key)
                (files / "mode").write_bytes(b"base")
                execsnap.publish_ref("base", {"object": key, "files_object": execsnap.capture_files(files),
                                              "files_source": str(files)})
                (images / "pages-1.img").write_bytes(b"x" * 65536)
                meta = {"object": execsnap.digest(images), "files_object": execsnap.files_digest(files),
                        "files_source": str(files), "branched_from": "base"}
                execsnap.save_delta("first", "base", images, files, meta, shared_blocks=True)
                blocks = {path.name for path in (store / "blocks").iterdir()}
                execsnap.save_delta("second", "base", images, files, meta, shared_blocks=True)
                self.assertEqual(blocks, {path.name for path in (store / "blocks").iterdir()})
                self.assertTrue(execsnap.audit_store()["ok"])
                with contextlib.redirect_stdout(io.StringIO()):
                    execsnap.garbage_collect(SimpleNamespace(apply=True))
                self.assertEqual(blocks, {path.name for path in (store / "blocks").iterdir()})
                archive, recovered = root / "backup.tar.gz", root / "recovered"
                backup_store.create_backup(store, archive)
                restore_backup.restore_backup(archive, recovered)
                with patch.object(execsnap, "ROOT", recovered):
                    self.assertEqual(execsnap.check_delta("second")["object"], meta["object"])
                block = next((store / "blocks").iterdir())
                original = block.read_bytes()
                block.write_bytes(b"corrupt")
                with self.assertRaisesRegex(ValueError, "hash"):
                    execsnap.check_delta("first")
                self.assertFalse(execsnap.audit_store()["ok"])
                block.write_bytes(original)
                execsnap.delta_path("first").unlink()
                execsnap.delta_path("second").unlink()
                with contextlib.redirect_stdout(io.StringIO()):
                    execsnap.garbage_collect(SimpleNamespace(apply=True))
                self.assertFalse(list((store / "blocks").iterdir()))


class MigrationFailureTests(unittest.TestCase):
    def test_destination_compatibility_mismatch_rejected(self):
        profile = {"version": 1, "host": {"arch": "other"}}
        with patch.object(migration_compat, "_host", return_value={"arch": "x86_64"}):
            with self.assertRaisesRegex(ValueError, "incompatible"):
                migration_compat.validate_profile(profile)

    def test_capture_failure_records_source_generation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp)), \
                patch.object(migration_compat, "capture_profile"), \
                patch.object(migration_cli.branch_runtime, "identity", return_value={"start_ticks": 4}), \
                patch.object(execsnap, "checkpoint", side_effect=RuntimeError("dump failed")):
            args = SimpleNamespace(name="source", pid=42)
            with self.assertRaisesRegex(RuntimeError, "dump failed"):
                migration_cli.capture(args, execsnap)
            record = json.loads((execsnap.ROOT / "migrations/source.json").read_text())
            self.assertEqual(record["identity"], {"start_ticks": 4})
            self.assertEqual(record["state"], "failed")

    def test_recycled_source_pid_is_never_resumed(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp)):
            directory = execsnap.ROOT / "migrations"
            directory.mkdir()
            (directory / "source.json").write_text(json.dumps({"pid": 42, "identity": {"start_ticks": 1}}))
            with patch.object(migration_cli.os, "pidfd_open", return_value=7, create=True), \
                    patch.object(migration_cli.os, "close"), \
                    patch.object(migration_cli.signal, "pidfd_send_signal", create=True) as send, \
                    patch.object(migration_cli.branch_runtime, "identity", return_value={"start_ticks": 2}):
                with self.assertRaisesRegex(ValueError, "identity"):
                    migration_cli.resume(SimpleNamespace(name="source", destination_stopped=True), execsnap)
                send.assert_not_called()

    def test_bundle_rejects_traversal_and_conflicts(self):
        import zipfile
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp) / "store"):
            archive = Path(tmp) / "bundle"
            with zipfile.ZipFile(archive, "w") as source:
                source.writestr("manifest.json", json.dumps({"format": migration_bundle.FORMAT,
                                 "leaf": "base", "refs": {"base": {"object": "a" * 64}}}))
                source.writestr("../escaped", b"bad")
            with self.assertRaises(ValueError):
                migration_bundle.import_bundle(execsnap, archive)
            self.assertFalse((Path(tmp) / "escaped").exists())
            self.assertFalse(execsnap.snapshot_path("base").exists())


class ContainerRestoreChecks(unittest.TestCase):
    def test_default_checkpoint_directory_receives_private_verified_copy(self):
        import container_runtime
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            daemon = root / "docker"
            container = "a" * 64
            directory = daemon / "containers" / container
            directory.mkdir(parents=True)
            work = root / "work"
            (work / "checkpoint").mkdir(parents=True)
            original = work / "checkpoint/inventory.img"
            original.write_bytes(b"checkpoint")
            with patch.object(container_runtime, "docker", return_value=json.dumps({"DockerRootDir": str(daemon)})):
                container_runtime.install_checkpoint(container, work, execsnap)
            installed = directory / "checkpoints/checkpoint/inventory.img"
            installed.write_bytes(b"local backend mutation")
            self.assertEqual(original.read_bytes(), b"checkpoint")
            with patch.object(container_runtime, "docker", return_value=json.dumps({"DockerRootDir": str(daemon)})):
                with self.assertRaises(ValueError):
                    container_runtime.install_checkpoint("../escape", work, execsnap)

    def test_docker_oom_default_normalizes_only_its_known_toggle(self):
        import container_runtime
        before = {"OomKillDisable": None, "Memory": 1024}
        after = {"OomKillDisable": False, "Memory": 1024}
        self.assertEqual(container_runtime.host_configuration(before), container_runtime.host_configuration(after))
        after["Memory"] = 2048
        self.assertNotEqual(container_runtime.host_configuration(before), container_runtime.host_configuration(after))


class StoreSerializationTests(unittest.TestCase):
    def test_cli_gc_waits_for_an_inflight_store_operation(self):
        import os
        import subprocess
        import sys
        import time
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store"
            marker = Path(tmp) / "holding"
            code = """import sys,time
from pathlib import Path
from store_lock import locked
with locked(Path(sys.argv[1])):
    Path(sys.argv[2]).write_text('held')
    time.sleep(1)
"""
            process = subprocess.Popen([sys.executable, "-c", code, str(store), str(marker)])
            try:
                deadline = time.monotonic() + 5
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertTrue(marker.exists())
                contender = subprocess.Popen([sys.executable, str(Path(execsnap.__file__)), "gc", "--apply"],
                                             env=dict(os.environ, EXECSNAP_STORE=str(store)),
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                time.sleep(.2)
                self.assertIsNone(contender.poll(), "gc bypassed an active store operation")
                output, error = contender.communicate(timeout=10)
                self.assertEqual(contender.returncode, 0, error)
                self.assertTrue(json.loads(output)["deleted"])
            finally:
                process.wait(timeout=5)
