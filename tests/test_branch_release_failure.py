"""Regression coverage for failure while a restored branch waits for release."""
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import branch_runtime


class ReleaseFailureTests(unittest.TestCase):
    def test_failed_release_records_outcome_without_resuming_workload(self):
        failures = (
            RuntimeError("execution ownership lease expired"),
            ValueError("group release token does not match this execution generation"),
            OSError("release file unavailable"),
            AttributeError("invalid release metadata"),
        )

        for failure in failures:
            with self.subTest(error=type(failure).__name__), tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                (work / "inner.pid").write_text("42")

                stdin = Mock()
                stdin.buffer.readline.return_value = b"prepare\n"

                with ExitStack() as stack:
                    stack.enter_context(redirect_stdout(io.StringIO()))

                    for name, options in (
                        ("os.getpid", {"return_value": 1}),
                        ("os.readlink", {"return_value": "1234"}),
                        ("os.close", {}),
                        ("check_lease", {}),
                        ("threading.Thread", {}),
                        ("enable_loopback", {}),
                        ("subprocess.run", {}),
                        ("validate_task", {}),
                        ("await_release", {"side_effect": failure}),
                    ):
                        stack.enter_context(
                            patch("branch_runtime." + name, **options)
                        )

                    stack.enter_context(
                        patch.object(
                            Path,
                            "iterdir",
                            return_value=iter((Path("/proc/1"), Path("/proc/42"))),
                        )
                    )
                    stack.enter_context(
                        patch("branch_runtime.sys.stdin", stdin)
                    )
                    kill = stack.enter_context(
                        patch("branch_runtime.os.kill")
                    )
                    waitpid = stack.enter_context(
                        patch("branch_runtime.os.waitpid")
                    )

                    branch_runtime.supervise(
                        work,
                        Path("/workspace"),
                        99,
                        "lease.json",
                        "release.json",
                        "generation",
                    )

                self.assertEqual(
                    json.loads((work / "outcome.json").read_text()),
                    {
                        "reason": "release_wait_failed",
                        "exit_code": 70,
                        "error": str(failure),
                    },
                )
                kill.assert_not_called()
                waitpid.assert_not_called()


if __name__ == "__main__":
    unittest.main()