import tempfile
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import execsnap


class IncrementalTests(unittest.TestCase):
    def test_restores_changed_page_and_file_tree(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp)/"store"):
            root = Path(tmp)
            images = root / "images"
            images.mkdir()
            original = b"a" * 8192
            (images / "pages-1.img").write_bytes(original)
            parent = execsnap.digest(images)
            dest = execsnap.ROOT / "objects" / parent
            dest.parent.mkdir(parents=True)
            images.rename(dest)
            files = root / "data"
            files.mkdir()
            (files / "removed").write_text("old")
            execsnap.publish_ref("base", {"object": parent, "files_object": execsnap.capture_files(files),
                                          "files_source": str(files)})
            images.mkdir()
            updated = original[:4096] + b"x" * 4096
            (images / "pages-1.img").write_bytes(updated)
            (files / "removed").unlink()
            (files / "empty").mkdir()
            key = execsnap.digest(images)
            meta = {"object": key, "files_object": execsnap.files_digest(files), "branched_from": "base",
                    "files_source": str(files)}
            execsnap.save_delta("delta", "base", images, files, meta)
            result = subprocess.run(
                [sys.executable, execsnap.__file__, "benchmark-delta", "delta", "--runs", "2"],
                check=True, capture_output=True, text=True,
                env=dict(os.environ, EXECSNAP_STORE=str(execsnap.ROOT)))
            timings = json.loads(result.stdout)
            self.assertEqual(timings["reconstructed_bytes"], len(updated))
            self.assertEqual(len(timings["samples"]), 2)
            for sample in timings["samples"]:
                self.assertEqual(sum(sample["parent_file_copies"].values()), 1)
                self.assertAlmostEqual(sample["total_ms"], sample["parent_verify_ms"] +
                                       sample["reconstruct_ms"] + sample["child_verify_ms"])
            self.assertFalse(list(execsnap.ROOT.glob("bench-*")))
            import zipfile
            with zipfile.ZipFile(execsnap.ROOT / "deltas/delta.zip") as archive:
                payload = sum(i.file_size for i in archive.infolist() if i.filename not in ("header", "manifest"))
                self.assertEqual(payload, 4096)
            with patch.object(execsnap.sys, "platform", "linux"), patch.object(execsnap, "restore_images") as launch:
                execsnap.restore_delta(SimpleNamespace(delta="delta", trace=True))
                _, _, private_images, sandbox, (private_files, mount_at) = launch.call_args.args
                trace = json.loads((private_images.parent / "timing.json").read_text())
                self.assertLessEqual(trace["handler_enter_ns"], trace["launch_start_ns"])
                self.assertLessEqual(trace["launch_start_ns"], trace["launch_return_ns"])
                self.assertGreater(trace["verification_and_reconstruction_ms"]["total_ms"], 0)
                self.assertTrue(sandbox)
                self.assertEqual(mount_at, files)
                self.assertEqual((private_images / "pages-1.img").read_bytes(), updated)
                (private_files / "local-edit").write_text("first restore")
                execsnap.restore_delta(SimpleNamespace(delta="delta"))
                second_files, _ = launch.call_args.args[-1]
                self.assertFalse((second_files / "local-edit").exists())
            self.assertFalse((execsnap.ROOT / "objects" / key).exists())
            (execsnap.ROOT / "deltas/broken.zip").write_bytes(b"truncated")
            report = execsnap.audit_store()
            self.assertFalse(report["ok"])
            self.assertEqual(report["deltas"]["delta"]["object"], key)
            self.assertEqual(report["deltas"]["broken"]["status"], "invalid")
            self.assertEqual([entry["delta"] for entry in report["errors"]], ["broken"])
            self.assertFalse((execsnap.ROOT / "objects" / key).exists())
            execsnap.expand_checkpoint(SimpleNamespace(delta="delta", name="restored"))
            self.assertEqual(execsnap.read_ref("restored"), meta)
            self.assertEqual((execsnap.ROOT/"objects"/key/"pages-1.img").read_bytes(), updated)
            self.assertEqual([p.name for p in execsnap.files_object(meta).iterdir()], ["empty"])
            (execsnap.ROOT / "refs/base").unlink()
            with self.assertRaises(FileNotFoundError):
                execsnap.check_delta("delta")
