import errno
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import private_copy


class PrivateCopyTests(unittest.TestCase):
    def test_filesystem_fallback_preserves_data_and_independent_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            destination = Path(tmp) / "destination"
            source.write_bytes(b"snapshot")
            copier = private_copy.PrivateCopier()
            with patch.object(private_copy, "FICLONE", 1), patch.object(
                private_copy, "ioctl", create=True, side_effect=OSError(errno.EXDEV, "cross-device")
            ):
                copier.copy_file(source, destination)
            self.assertEqual(destination.read_bytes(), b"snapshot")
            destination.write_bytes(b"branch")
            self.assertEqual(source.read_bytes(), b"snapshot")
            self.assertEqual(copier.counts(), {"reflinked_files": 0, "copied_files": 1})

    def test_io_failure_aborts_instead_of_copying(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            source.write_bytes(b"data")
            copier = private_copy.PrivateCopier()
            with patch.object(private_copy, "FICLONE", 1), patch.object(
                private_copy, "ioctl", create=True, side_effect=OSError(errno.EIO, "I/O error")
            ), self.assertRaises(OSError) as caught:
                copier.copy_file(source, Path(tmp) / "destination")
            self.assertEqual(caught.exception.errno, errno.EIO)
            self.assertEqual(copier.counts(), {"reflinked_files": 0, "copied_files": 0})

    @unittest.skipIf(private_copy.FICLONE is None, "Python does not expose FICLONE")
    def test_native_reflink_is_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            destination = Path(tmp) / "destination"
            original = b"base" * 16384
            source.write_bytes(original)
            copier = private_copy.PrivateCopier()
            copier.copy_file(source, destination)
            if copier.reflinked == 0:
                self.skipTest("test filesystem used the copy fallback")
            self.assertEqual(destination.read_bytes(), original)
            with destination.open("r+b") as branch:
                branch.write(b"edit")
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(destination.read_bytes(), b"edit" + original[4:])
