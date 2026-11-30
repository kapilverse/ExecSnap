import json
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import execsnap


class RunTests(unittest.TestCase):
    def test_isolated_launch_wraps_unshare_and_records_metadata(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary)), patch.object(execsnap.sys, "platform", "linux"), patch.object(execsnap.shutil, "which", return_value="unshare"), patch.object(execsnap.subprocess, "Popen") as popen:
            popen.return_value.pid = 1234
            # This test exercises the non-root path on every host, including EC2.
            identity_patch = patch.object(execsnap.os, "geteuid", return_value=1000, create=True)
            identity_patch.start()
            self.addCleanup(identity_patch.stop)
            with patch.object(execsnap.branch_runtime, "identity", return_value={"start_ticks": 7}) as identity:
                execsnap.run(SimpleNamespace(name="job", isolated=True, program=["--", "python3", "worker.py"]))
            command = popen.call_args.args[0]
            self.assertEqual(command[:10], ["unshare", "--user", "--map-root-user", "--mount", "--propagation", "private", "--pid", "--fork", "--mount-proc", "--net"])
            metadata = json.loads((Path(temporary) / "runs" / "job.json").read_text())
            self.assertTrue(metadata["isolated"])
            identity.assert_called_once_with(metadata["workload_pid"])
            self.assertEqual(metadata["identity"], {"start_ticks": 7})

    def test_checkpoint_run_uses_recorded_workload_pid(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary)), patch.object(execsnap, "checkpoint") as checkpoint:
            runs = Path(temporary) / "runs"
            runs.mkdir()
            (runs / "job.json").write_text(json.dumps({"workload_pid": 4321, "isolated": False}))
            execsnap.checkpoint_run(SimpleNamespace(run="job", name="snap", files=None))
            self.assertEqual(checkpoint.call_args.args[0].pid, 4321)

    def test_checkpoint_run_rejects_nested_pid_namespace(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary)):
            runs = Path(temporary) / "runs"
            runs.mkdir()
            (runs / "job.json").write_text(json.dumps({"workload_pid": 4321, "isolated": True}))
            with self.assertRaisesRegex(RuntimeError, "nested PID namespace"):
                execsnap.checkpoint_run(SimpleNamespace(run="job", name="snap", files=None))

    def test_branch_run_records_restored_process(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary)), patch.object(execsnap, "branch") as branch, patch.object(execsnap, "restore", return_value=4444) as restore, patch.object(execsnap.branch_runtime, "identity", return_value={"start_ticks": 5}):
            execsnap.branch_run(SimpleNamespace(source="base", name="branch-a"))
            branch.assert_called_once()
            self.assertTrue(restore.call_args.args[0].sandbox)
            data = json.loads((Path(temporary) / "runs" / "branch-a.json").read_text())
            self.assertEqual(data["workload_pid"], 4444)
            self.assertEqual(data["identity"], {"start_ticks": 5})
            self.assertEqual(data["restored_from"], "base")
            self.assertTrue(data["isolated"])
            self.assertEqual(data["isolation_mode"], "criu-ns-pid-mount")

    def test_status_reports_running_and_stopped_runs(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary)), patch.object(execsnap, "process_alive", side_effect=lambda pid: pid == 10), patch("sys.stdout", new_callable=io.StringIO) as output:
            runs = Path(temporary) / "runs"
            runs.mkdir()
            (runs / "alive.json").write_text(json.dumps({"workload_pid": 10}))
            (runs / "gone.json").write_text(json.dumps({"workload_pid": 11}))
            execsnap.status(SimpleNamespace())
            result = json.loads(output.getvalue())
            self.assertEqual([entry["state"] for entry in result], ["running", "stopped"])

    def test_stop_signals_only_the_recorded_workload_generation(self):
        recorded = {"start_ticks": 20, "boot": "boot"}
        replacement = {"start_ticks": 21, "boot": "boot"}
        record = {"workload_pid": 9876, "identity": recorded}
        for observations, expect_open, expect_signal in [
                ([recorded, recorded], True, True),
                ([replacement], False, False),
                ([recorded, replacement], True, False),
                ([recorded, ProcessLookupError()], True, False)]:
            with self.subTest(observations=observations), \
                    patch.object(execsnap.sys, "platform", "linux"), \
                    patch.object(execsnap, "run_metadata", return_value=(None, record)), \
                    patch.object(execsnap.branch_runtime, "identity", side_effect=observations), \
                    patch.object(execsnap.os, "pidfd_open", return_value=17, create=True) as open_fd, \
                    patch.object(execsnap.signal, "pidfd_send_signal", create=True) as send, \
                    patch.object(execsnap.os, "close") as close, patch.object(execsnap.os, "kill") as kill:
                execsnap.stop_run(SimpleNamespace(name="job"))
                if expect_open:
                    open_fd.assert_called_once_with(9876)
                    close.assert_called_once_with(17)
                else:
                    open_fd.assert_not_called()
                    close.assert_not_called()
                if expect_signal:
                    send.assert_called_once_with(17, execsnap.signal.SIGTERM)
                else:
                    send.assert_not_called()
                kill.assert_not_called()

    def test_stop_refuses_legacy_record_without_identity(self):
        with patch.object(execsnap, "run_metadata", return_value=(None, {"pid": 9876})), \
                patch.object(execsnap.os, "pidfd_open", create=True) as open_fd, \
                patch.object(execsnap.os, "kill") as kill:
            with self.assertRaisesRegex(ValueError, "identity"):
                execsnap.stop_run(SimpleNamespace(name="job"))
            open_fd.assert_not_called()
            kill.assert_not_called()

    @unittest.skipUnless(sys.platform == "linux" and hasattr(os, "pidfd_open") and
                         hasattr(signal, "pidfd_send_signal"), "requires Linux pidfds")
    def test_stop_managed_linux_child(self):
        children = []
        popen = subprocess.Popen
        def launch(*args, **kwargs):
            child = popen(*args, **kwargs)
            children.append(child)
            return child
        with tempfile.TemporaryDirectory() as tmp, patch.object(execsnap, "ROOT", Path(tmp)):
            try:
                with patch.object(execsnap.subprocess, "Popen", side_effect=launch):
                    execsnap.run(SimpleNamespace(name="worker", isolated=False,
                                                 program=[sys.executable, "-c", "import time; time.sleep(30)"]))
                child, = children
                record = execsnap.run_metadata("worker")[1]
                self.assertEqual(record["identity"], execsnap.branch_runtime.identity(child.pid))
                execsnap.stop_run(SimpleNamespace(name="worker"))
                self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=5)
