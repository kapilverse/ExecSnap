import io
import json
import os
from pathlib import Path
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

import execsnap
import incremental


class PackedDeltaTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        store_patch = patch.object(execsnap, "ROOT", self.store)
        store_patch.start()
        self.addCleanup(store_patch.stop)
        self.images = self.root / "images"
        self.files = self.root / "files"
        self.images.mkdir()
        self.files.mkdir()
        self.pages = self.images / "pages-1.img"
        self.setting = self.files / "mode.txt"
        self.setting.write_bytes(b"base")

    def parent(self, pages):
        self.pages.write_bytes(pages)
        key = execsnap.digest(self.images)
        shutil.copytree(self.images, self.store / "objects" / key)
        ref = {"object": key, "files_object": execsnap.capture_files(self.files),
               "files_source": str(self.files)}
        execsnap.publish_ref("base", ref)
        return ref

    def revision(self):
        return {"object": execsnap.digest(self.images), "files_object": execsnap.files_digest(self.files),
                "files_source": str(self.files), "branched_from": "base", "pid": 1234, "created_at": 42}

    def write_legacy(self):
        # Literal output of the original one-member-per-block format.
        block = 4096
        parent = self.parent(b"A" * (3 * block))
        first, last = b"B" * block, b"C" * block
        self.pages.write_bytes(first + b"A" * block + last)
        meta = self.revision()
        manifest = [
            ["images", self.pages.name, stat.S_IMODE(self.pages.stat().st_mode),
             [3 * block, [[0, "1-0"], [2 * block, "1-8192"]]]],
            ["files", self.setting.name, stat.S_IMODE(self.setting.stat().st_mode), [4, []]],
        ]
        archive = execsnap.delta_path("legacy")
        archive.parent.mkdir()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
            output.writestr("1-0", first)
            output.writestr("1-8192", last)
            output.writestr("manifest", json.dumps(manifest))
            output.writestr("header", json.dumps({"version": 1, "parent": "base", "revision": meta,
                                                  "parent_images": parent["object"], "parent_files": parent["files_object"]}))
        return meta

    def cli(self, *args, check=True):
        return subprocess.run([sys.executable, execsnap.__file__, *args], check=check,
                              text=True, capture_output=True, env=dict(os.environ, EXECSNAP_STORE=str(self.store)))

    def test_repack_and_compare_legacy_revision(self):
        meta = self.write_legacy()
        original = execsnap.delta_path("legacy").read_bytes()
        self.cli("repack-delta", "legacy", "packed")
        result = self.cli("benchmark-delta", "legacy", "--compare", "packed", "--runs", "2")
        report = json.loads(result.stdout)
        self.assertEqual(report["revision"]["object"], meta["object"])
        self.assertEqual(report["revision"]["files_object"], meta["files_object"])
        baseline, candidate = report["baseline"], report["candidate"]
        self.assertEqual(baseline["archive_layout"], {"version": 1, "payload_members": 2, "changed_bytes": 8192})
        self.assertEqual(candidate["archive_layout"], {"version": 3, "payload_members": 1, "changed_bytes": 8192})
        self.assertEqual(len(candidate["samples"]), 2)
        paired = [a["reconstruct_ms"] - b["reconstruct_ms"]
                  for a, b in zip(baseline["samples"], candidate["samples"])]
        self.assertAlmostEqual(report["median_paired_reconstruct_saving_ms"], statistics.median(paired))
        packed_bytes = execsnap.delta_path("packed").read_bytes()
        self.assertNotEqual(self.cli("repack-delta", "legacy", "packed", check=False).returncode, 0)
        self.assertEqual(execsnap.delta_path("packed").read_bytes(), packed_bytes)
        self.assertEqual(execsnap.delta_path("legacy").read_bytes(), original)
        self.assertFalse((self.store / "objects" / meta["object"]).exists())

    def test_sparse_changes_cross_pack_boundary_and_restore_truncated_tail(self):
        block = 4096
        original = b"A" * (540 * block)
        parent = self.parent(original)
        child = bytearray(original[:530 * block + 17])
        for page in [1, *range(0, 520, 2)]:
            child[page * block:(page + 1) * block] = b"B" * block
        child[-17:] = b"C" * 17
        self.pages.write_bytes(child)
        execsnap.save_delta("packed", "base", self.images, self.files, self.revision())
        with zipfile.ZipFile(execsnap.delta_path("packed")) as archive:
            entry = next(e for e in json.loads(archive.read("manifest")) if e[0] == "images")
            size, packs = entry[3]
            self.assertEqual(size, len(child))
            self.assertEqual(len(packs), 2)
            self.assertEqual(packs[0][1][0], [0, 3 * block])
            self.assertEqual(archive.getinfo(packs[0][0]).file_size, incremental.PACK_BYTES)
            self.assertEqual(packs[-1][1][-1], [530 * block, 17])
        with tempfile.TemporaryDirectory(dir=self.root) as work:
            _, images, _ = execsnap.reconstruct_checkpoint("packed", Path(work))
            self.assertEqual((images / self.pages.name).read_bytes(), child)
        self.assertEqual((self.store / "objects" / parent["object"] / self.pages.name).read_bytes(), original)

    def test_comparison_rejects_different_files_with_same_memory(self):
        self.write_legacy()
        self.setting.write_bytes(b"different")
        execsnap.save_delta("other", "base", self.images, self.files, self.revision())
        result = self.cli("benchmark-delta", "legacy", "--compare", "other", "--runs", "1", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("same parent and child hashes", result.stderr)
        self.assertFalse(list(self.store.glob("bench-*")))

    def test_directory_only_change_needs_no_payload(self):
        self.parent(b"same memory")
        (self.files / "empty").mkdir()
        meta = self.revision()
        execsnap.save_delta("dirs", "base", self.images, self.files, meta)
        verified = execsnap.check_delta("dirs")
        self.assertEqual(verified["files_object"], meta["files_object"])
        self.assertEqual(verified["archive_layout"], {"version": 3, "payload_members": 0, "changed_bytes": 0})

    def test_failed_repack_verification_publishes_nothing(self):
        self.write_legacy()

        def write_broken(archive, *args):
            archive.write_bytes(b"incomplete archive")

        with patch.object(execsnap, "write_checkpoint_archive", side_effect=write_broken):
            with self.assertRaisesRegex(ValueError, "invalid delta archive"):
                execsnap.repack_delta(SimpleNamespace(delta="legacy", name="packed"))
        self.assertEqual([path.name for path in (self.store / "deltas").iterdir()], ["legacy.zip"])
        execsnap.check_delta("legacy")

    def test_invalid_packed_ranges_are_rejected(self):
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as archive:
            archive.writestr("pack", b"abcd")
        with zipfile.ZipFile(raw) as archive:
            for ranges in ([[0, 2], [1, 2]], [[0, 3]], [[7, 4]], [[0, -1]], [[0, 5]]):
                with self.subTest(ranges=ranges), self.assertRaises(ValueError):
                    incremental.apply_patches(archive, io.BytesIO(), 8, [["pack", ranges]], 2)


if __name__ == "__main__":
    unittest.main()
