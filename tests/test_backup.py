import json
import io
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import backup_store
import restore_backup


class BackupTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows filename rules")
    def test_restore_rejects_names_that_change_meaning_on_windows(self):
        for name in ("files/chapter:notes", "files/chapter\\notes", "files/CON.txt", "files/chapter."):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                archive = Path(tmp) / "backup.tar.gz"
                destination = Path(tmp) / "restored"
                with tarfile.open(archive, "w:gz") as tar:
                    payload = b'{"format":1,"files":[]}'
                    manifest = tarfile.TarInfo("manifest.json")
                    manifest.size = len(payload)
                    tar.addfile(manifest, io.BytesIO(payload))
                    directory = tarfile.TarInfo(name)
                    directory.type = tarfile.DIRTYPE
                    tar.addfile(directory)
                with self.assertRaisesRegex(ValueError, "Windows archive member"):
                    restore_backup.restore_backup(archive, destination)
                self.assertFalse(destination.exists())

    def test_restore_checks_native_destination_before_creating_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive, destination = Path(tmp) / "backup.tar.gz", Path(tmp) / "restored"
            with tarfile.open(archive, "w:gz") as tar:
                payload = b'{"format":1,"files":[]}'
                manifest = tarfile.TarInfo("manifest.json")
                manifest.size = len(payload)
                tar.addfile(manifest, io.BytesIO(payload))
                directory = tarfile.TarInfo("files/chapter")
                directory.type = tarfile.DIRTYPE
                tar.addfile(directory)
            resolve = Path.resolve
            redirected = Path(tmp) / "redirected"
            def native_resolution(path, *args, **kwargs):
                if path.name == "chapter":
                    return redirected
                return resolve(path, *args, **kwargs)
            with patch.object(Path, "resolve", native_resolution):
                with self.assertRaisesRegex(ValueError, "outside its store directory"):
                    restore_backup.restore_backup(archive, destination)
            self.assertFalse(redirected.exists())
            self.assertFalse(destination.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits required")
    def test_backup_restores_private_and_executable_modes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "store"
            folder = root / "files" / "example"
            folder.mkdir(parents=True)
            program = folder / "worker"
            program.write_bytes(b"worker")
            folder.chmod(0o700)
            program.chmod(0o750)
            archive = Path(temporary) / "backup.tar.gz"
            recovered = Path(temporary) / "recovered"
            with patch.object(backup_store.execsnap, "audit_store", return_value={"ok": True}):
                backup_store.create_backup(root, archive)
            restore_backup.restore_backup(archive, recovered)
            restored_folder = recovered / "files" / "example"
            self.assertEqual(restored_folder.stat().st_mode & 0o777, 0o700)
            self.assertEqual((restored_folder / "worker").stat().st_mode & 0o777, 0o750)

    def test_backup_writes_manifest_after_successful_audit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "store"
            (root / "refs").mkdir(parents=True)
            (root / "refs" / "base").write_text('{"object":"unused"}\n')
            destination = Path(temporary) / "backup.tar.gz"
            with patch.object(backup_store.execsnap, "audit_store", return_value={"ok": True}):
                report = backup_store.create_backup(root, destination)
            self.assertEqual(report["files"], 1)
            with tarfile.open(destination) as archive:
                manifest = json.loads(archive.extractfile("manifest.json").read())
                self.assertEqual(manifest["files"][0]["path"], "refs/base")

    def test_backup_rejects_existing_destination_and_failed_audit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "store"; root.mkdir()
            destination = Path(temporary) / "backup.tar.gz"; destination.write_text("existing")
            with self.assertRaises(FileExistsError):
                backup_store.create_backup(root, destination)
            destination.unlink()
            with patch.object(backup_store.execsnap, "audit_store", return_value={"ok": False}):
                with self.assertRaisesRegex(RuntimeError, "fsck"):
                    backup_store.create_backup(root, destination)

    def test_backup_round_trip_restores_immutable_store(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "store"
            (root / "objects" / "abc").mkdir(parents=True)
            (root / "objects" / "abc" / "memory.img").write_bytes(b"checkpoint")
            archive, recovered = Path(temporary) / "backup.tar.gz", Path(temporary) / "recovered"
            with patch.object(backup_store.execsnap, "audit_store", return_value={"ok": True}):
                backup_store.create_backup(root, archive)
            report = restore_backup.restore_backup(archive, recovered)
            self.assertEqual(report["files"], 1)
            self.assertEqual((recovered / "objects" / "abc" / "memory.img").read_bytes(), b"checkpoint")

    def test_restore_rejects_existing_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive, destination = Path(temporary) / "empty.tar.gz", Path(temporary) / "existing"
            destination.mkdir()
            with tarfile.open(archive, "w:gz") as output:
                payload = b'{"format":1,"files":[]}'
                info = tarfile.TarInfo("manifest.json"); info.size = len(payload)
                output.addfile(info, __import__("io").BytesIO(payload))
            with self.assertRaises(FileExistsError):
                restore_backup.restore_backup(archive, destination)


if __name__ == "__main__":
    unittest.main()
