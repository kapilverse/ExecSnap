import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import execsnap
import migration_cli
import node_agent


class NodeAgentTests(unittest.TestCase):
    def test_slow_catalog_scan_does_not_block_heartbeats(self):
        agent = node_agent.Agent.__new__(node_agent.Agent)
        agent.node, agent.session, agent.boot, agent.cluster = "node", "session", "boot", "cluster"
        agent.stopping, agent.catalog_at, agent.catalog_thread = False, 0, None
        agent.tasks, agent.catalog = {}, {}
        agent.client = Mock()
        agent.client.request.return_value = {"cluster": "cluster", "lease_seconds": 20, "jobs": []}
        started, release = threading.Event(), threading.Event()
        def scan():
            started.set()
            release.wait(5)
        agent.scan_catalog = scan
        try:
            agent.tick()
            self.assertTrue(started.wait(1))
            self.assertEqual(agent.client.request.call_count, 1)
            agent.tick()
            self.assertEqual(agent.client.request.call_count, 2)
        finally:
            release.set()
            agent.catalog_thread.join(timeout=2)

    def test_changed_checkpoint_cannot_start_under_old_assignment(self):
        ref = {"object": "a" * 64, "files_object": "b" * 64,
               "files_source": "/srv/app", "migration_profile": {"version": 1}}
        with patch.object(migration_cli, "check"), patch.object(execsnap, "read_ref", return_value=ref), \
                patch.object(execsnap, "fork_execution") as fork:
            with self.assertRaisesRegex(ValueError, "changed"):
                migration_cli.restore(SimpleNamespace(name="base", run="task", expected_identity="c" * 64), execsnap)
            fork.assert_not_called()


    def test_release_ack_waits_for_an_older_checkpoint_action(self):
        agent = node_agent.Agent.__new__(node_agent.Agent)
        agent.directory = Path("unused")
        command = {"checkpoint": "group", "job": "job", "action": "release"}
        agent.checkpoint_commands = {("group", "job"): command}
        worker = Mock()
        worker.is_alive.return_value = True
        agent.checkpoint_workers = {("group", "job"): worker}
        with patch.object(node_agent.distributed_runtime, "report", return_value={"state": "released"}) as report:
            self.assertEqual(agent.checkpoint_reports(), [])
            report.assert_not_called()
            worker.is_alive.return_value = False
            self.assertEqual(agent.checkpoint_reports(), [{"state": "released"}])
