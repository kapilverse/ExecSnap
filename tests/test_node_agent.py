import json
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import execsnap
import migration_cli
import node_agent
from coordination import Coordinator


class NodeAgentTests(unittest.TestCase):
    def observation_agent(self, root):
        agent = node_agent.Agent.__new__(node_agent.Agent)
        agent.store, agent.session, agent.tasks, agent.processes = Path(root), 'session', {}, {}
        agent.tasks_dir = Path(root) / 'tasks'
        agent.tasks_dir.mkdir()
        task = dict(id='job', session='session', fence='fence', run='run', lease_file='lease', phase='launching')
        return agent, task

    def test_unstarted_assignment_reports_its_outcome_to_coordinator(self):
        identity = 'a' * 64
        cases = [
            ('missing', {}, False, False, 'failed', 'checkpoint'),
            ('replaced', {'base': 'b' * 64}, False, False, 'failed', 'checkpoint'),
            ('shutdown', {'base': identity}, True, False, 'failed', 'stopping'),
            ('cancel', {'base': identity}, False, True, 'cancelled', 'cancel'),
        ]
        for case, catalog, stopping, cancel, expected, reason in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as root:
                agent, _ = self.observation_agent(root)
                agent.boot, agent.catalog, agent.stopping = 'boot', catalog, stopping
                coordinator = Coordinator(Path(root) / 'cluster.db')
                coordinator.add_node('node', 'n' * 48, 1, {})
                job = coordinator.submit({'snapshot': 'base', 'identity': identity, 'run': 'work'}, 'request')
                heartbeat = dict(session=agent.session, boot=agent.boot, catalog={'base': identity}, reports=[])
                assigned, = coordinator.heartbeat('node', heartbeat)['jobs']
                if cancel:
                    coordinator.cancel(job['id'])
                    assigned, = coordinator.heartbeat('node', heartbeat)['jobs']
                with patch.object(node_agent.subprocess, 'Popen') as launch:
                    agent.launch(assigned, 1000)
                    launch.assert_not_called()
                # Reconcile from disk, as on a same-boot restart before the next heartbeat.
                task = json.loads((agent.tasks_dir / (job['id'] + '.json')).read_text())
                self.assertEqual(json.loads(Path(task['lease_file']).read_text())['deadline'], 0)
                heartbeat.update(catalog=catalog, reports=[agent.observe(task)])
                for _ in range(2):
                    self.assertEqual(coordinator.heartbeat('node', heartbeat)['jobs'], [])
                recorded, = coordinator.list_jobs()
                self.assertEqual(recorded['state'], expected)
                self.assertIn(reason, recorded['error'])

    def test_legacy_cancelled_prelaunch_record_cannot_report_success(self):
        with tempfile.TemporaryDirectory() as root:
            agent, task = self.observation_agent(root)
            task['phase'] = 'cancelled'
            self.assertEqual(agent.observe(task)['state'], 'failed')
            # An older agent may already have sent 'completed' and lost the
            # acknowledgement. Reconcile the terminal job without replaying it.
            agent.node, agent.boot, agent.client = 'node', 'boot', Mock()
            task['lease_file'] = str(agent.tasks_dir / 'job.lease')
            agent.save(task)
            agent.client.request.return_value = {'jobs': [dict(id='job', fence='fence',
                                                               session='session', state='completed')]}
            agent.retire_stale_reports()
            self.assertTrue(agent.tasks['job']['acked'])
            self.assertIsNone(agent.observe(agent.tasks['job']))

    def test_observed_preflight_failure_is_durable_but_interrupted_launch_stays_unknown(self):
        with tempfile.TemporaryDirectory() as root:
            agent, task = self.observation_agent(root)
            self.assertEqual(agent.observe(task)['state'], 'unknown')
            child = Mock(returncode=1)
            child.poll.return_value = 1
            agent.processes['job'] = child
            self.assertEqual(agent.observe(task)['state'], 'failed')
            agent.processes.clear()
            self.assertEqual(agent.observe(agent.tasks['job'])['state'], 'failed')

    def test_prepared_peer_shutdown_uses_supervisor_outcome(self):
        with tempfile.TemporaryDirectory() as root:
            agent, task = self.observation_agent(root)
            runs = Path(root) / 'runs'
            runs.mkdir()
            outcome = Path(root) / 'outcome.json'
            outcome.write_text(json.dumps({'exit_code': 70, 'reason': 'lease_expired'}))
            (runs / 'run.json').write_text(json.dumps(dict(identity={}, lease_file='lease', state='prepared', outcome_file=str(outcome))))
            with patch.object(execsnap, 'branch_alive', return_value=False):
                self.assertEqual(agent.observe(task)['state'], 'failed')

    def test_paused_readiness_requires_persisted_supervisor_acknowledgement(self):
        with tempfile.TemporaryDirectory() as root:
            agent, task = self.observation_agent(root)
            runs = Path(root) / 'runs'
            runs.mkdir()
            (runs / 'run.json').write_text(json.dumps(dict(identity={'start_ticks': 1}, lease_file='lease', state='starting', release_file='gate')))
            with patch.object(execsnap, 'branch_alive', return_value=True):
                self.assertIsNone(agent.observe(task))

    def test_group_gate_requires_global_authorization_and_is_published_once(self):
        with tempfile.TemporaryDirectory() as root:
            agent, task = self.observation_agent(root)
            gate = Path(root) / 'release'
            task['release_file'] = str(gate)
            agent.tasks['job'] = task
            agent.node, agent.boot, agent.cluster, agent.stopping = 'node', 'boot', 'cluster', False
            agent.catalog, agent.checkpoint_commands = {}, {}
            agent.refresh_catalog = Mock()
            agent.observe, agent.renew = Mock(return_value=None), Mock()
            agent.client = Mock()
            job = dict(id='job', fence='fence', session='session', stop_requested=False)
            response = dict(cluster='cluster', lease_seconds=20, jobs=[job], release_jobs=[])
            agent.client.request.return_value = response
            agent.tick()
            self.assertFalse(gate.exists())
            response['release_jobs'] = ['job']
            job['stop_requested'] = True
            agent.tick()
            self.assertFalse(gate.exists())
            job['stop_requested'] = False
            agent.tick()
            self.assertEqual(json.loads(gate.read_text()), {'token':'fence'})
            with patch.object(execsnap, 'write_runtime') as write:
                agent.tick()
                write.assert_not_called()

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
