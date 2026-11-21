import json
import io
from pathlib import Path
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
            execsnap.run(SimpleNamespace(name="job", isolated=True, program=["--", "python3", "worker.py"]))
            command = popen.call_args.args[0]
            self.assertEqual(command[:10], ["unshare", "--user", "--map-root-user", "--mount", "--propagation", "private", "--pid", "--fork", "--mount-proc", "--net"])
            metadata = json.loads((Path(temporary) / "runs" / "job.json").read_text())
            self.assertTrue(metadata["isolated"])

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
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary)), patch.object(execsnap, "branch") as branch, patch.object(execsnap, "restore", return_value=4444) as restore, patch.object(execsnap, "process_alive", return_value=True):
            execsnap.branch_run(SimpleNamespace(source="base", name="branch-a"))
            branch.assert_called_once()
            self.assertTrue(restore.call_args.args[0].sandbox)
            data = json.loads((Path(temporary) / "runs" / "branch-a.json").read_text())
            self.assertEqual(data["workload_pid"], 4444)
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

    def test_stop_sends_sigterm_to_live_workload(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(execsnap, "ROOT", Path(temporary)), patch.object(execsnap, "process_alive", return_value=True), patch.object(execsnap.os, "kill") as kill:
            runs = Path(temporary) / "runs"
            runs.mkdir()
            (runs / "job.json").write_text(json.dumps({"workload_pid": 9876}))
            execsnap.stop_run(SimpleNamespace(name="job"))
            kill.assert_called_once_with(9876, execsnap.signal.SIGTERM)
