import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import branch_runtime


class OwnershipLeaseTests(unittest.TestCase):
    def test_expired_missing_boot_and_nonfinite_leases_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lease"
            boot = "test-boot"
            real_read = Path.read_text
            def read(value, *args, **kwargs):
                if value.as_posix() == "/proc/sys/kernel/random/boot_id":
                    return boot
                return real_read(value, *args, **kwargs)
            with patch.object(Path, "read_text", read):
                for value in ([], {"boot": boot, "deadline": 0},
                              {"boot": "different", "deadline": time.monotonic() + 60},
                              {"boot": boot, "deadline": float("inf")}):
                    path.write_text(json.dumps(value))
                    with self.subTest(value=value), self.assertRaises((ValueError, RuntimeError)):
                        branch_runtime.check_lease(path)
                path.write_text(json.dumps({"boot": boot, "deadline": time.monotonic() + 60}))
                branch_runtime.check_lease(path)


    def test_watchdog_exits_even_when_recording_the_outcome_fails(self):
        import contextlib
        import io
        with patch.object(branch_runtime, "check_lease", side_effect=RuntimeError("expired")),                 patch.object(branch_runtime, "write_outcome", side_effect=OSError("disk full")),                 patch.object(branch_runtime.os, "_exit", side_effect=SystemExit) as terminate,                 contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                branch_runtime.watch_lease("lease", Path("work"))
            terminate.assert_called_once_with(70)

    def test_supervisor_outcome_is_published_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            branch_runtime.write_outcome(work, {"reason": "exited", "exit_code": 0})
            branch_runtime.write_outcome(work, {"reason": "lease_expired", "exit_code": 70})
            self.assertEqual(json.loads((work / "outcome.json").read_text())["exit_code"], 0)
            self.assertEqual([path.name for path in work.iterdir()], ["outcome.json"])


    def test_watchdog_exits_even_when_diagnostic_output_fails(self):
        with patch.object(branch_runtime, "check_lease", side_effect=RuntimeError("expired")),                 patch("builtins.print", side_effect=OSError("disk full")),                 patch.object(branch_runtime.os, "_exit", side_effect=SystemExit) as terminate:
            with self.assertRaises(SystemExit):
                branch_runtime.watch_lease("lease", Path("work"))
            terminate.assert_called_once_with(70)
