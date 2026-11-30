import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import distributed_runtime
import execsnap
from coordination import Coordinator, Conflict


class CheckpointBarrierTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.database = Path(tmp.name) / "cluster.db"
        self.now = 1000
        self.coordinator = Coordinator(self.database, lease_seconds=20, clock=lambda: self.now)
        self.jobs = {}
        for node in ("a", "b"):
            self.coordinator.add_node(node, node * 48, 1, {})
            job = self.coordinator.submit({"snapshot": "base", "identity": "a" * 64, "run": "run-" + node}, node)
            self.jobs[node] = job["id"]
            response = self.heartbeat(node)
            owned = response["jobs"][0]
            self.heartbeat(node, reports=[{"id": owned["id"], "fence": owned["fence"], "state": "running"}])

    def heartbeat(self, node, *, reports=None, checkpoint_reports=None):
        return self.coordinator.heartbeat(node, {"session": node, "boot": node, "catalog": {"base": "a" * 64},
                                               "reports": reports or [], "checkpoint_reports": checkpoint_reports or []})

    def create(self, name="batch"):
        return self.coordinator.checkpoints.create(name, list(self.jobs.values()), name, timeout=15)

    def ack(self, node, command, state, **extra):
        value = {key: command[key] for key in ("checkpoint", "job", "fence")}
        return self.heartbeat(node, checkpoint_reports=[{**value, "state": state, **extra}])

    def commands(self):
        return {node: self.heartbeat(node)["checkpoints"][0] for node in self.jobs}

    def prepare(self):
        group = self.create()
        commands = self.commands()
        self.ack("a", commands["a"], "frozen")
        self.ack("b", commands["b"], "frozen")
        return group, self.commands()

    def artifact(self, command):
        return {"snapshot": command["snapshot"], "object": "c" * 64, "files_object": "v2-" + "d" * 64}

    def test_global_barrier_and_atomic_manifest(self):
        group = self.create()
        commands = self.commands()
        self.ack("a", commands["a"], "frozen")
        self.assertEqual(self.coordinator.checkpoints.get(group["id"])["state"], "freezing")
        self.assertEqual(self.commands()["a"]["action"], "freeze")
        self.ack("b", commands["b"], "frozen")
        commands = self.commands()
        self.assertTrue(all(command["action"] == "capture" for command in commands.values()))
        self.ack("a", commands["a"], "prepared", artifact=self.artifact(commands["a"]))
        self.assertIsNone(self.coordinator.checkpoints.get(group["id"])["manifest"])
        self.ack("b", commands["b"], "prepared", artifact=self.artifact(commands["b"]))
        item = self.coordinator.checkpoints.get(group["id"])
        self.assertEqual(item["state"], "committed")
        self.assertEqual(len(item["manifest"]["participants"]), 2)
        self.assertEqual(len(item["manifest_hash"]), 64)
        for node, command in self.commands().items():
            self.assertEqual(command["action"], "release")
            self.ack(node, command, "released")
        self.assertTrue(self.coordinator.checkpoints.get(group["id"])["released"])

    def test_failure_never_publishes_partial_manifest(self):
        group, commands = self.prepare()
        self.ack("a", commands["a"], "prepared", artifact=self.artifact(commands["a"]))
        self.ack("b", commands["b"], "failed", error="injected dump failure")
        item = self.coordinator.checkpoints.get(group["id"])
        self.assertEqual(item["state"], "aborted")
        self.assertIsNone(item["manifest"])
        self.assertTrue(all(command["action"] == "release" for command in self.commands().values()))

    def test_preflight_failure_survives_restart_and_aborts_checkpoint(self):
        group = self.create()
        command = self.commands()["a"]
        store = self.database.parent / "store"
        directory = store / "agent-a" / "checkpoints"
        with patch.object(execsnap, "ROOT", store), patch.object(distributed_runtime, "send") as send:
            with self.assertRaisesRegex(ValueError, "assignment is stale") as failure:
                distributed_runtime.handle(execsnap, None, command, directory)
            self.assertFalse(distributed_runtime.journal_path(directory, command).exists())
            distributed_runtime.failed(execsnap, command, directory, failure.exception)

            self.coordinator = Coordinator(self.database, lease_seconds=20, clock=lambda: self.now)
            command = self.commands()["a"]
            report = distributed_runtime.report(execsnap, command, directory)
            self.assertEqual(report, {**distributed_runtime.proof(command), "state": "failed",
                                      "error": str(failure.exception)})
            release, = self.heartbeat("a", checkpoint_reports=[report])["checkpoints"]
            item = self.coordinator.checkpoints.get(group["id"])
            self.assertEqual(item["state"], "aborted")
            self.assertEqual(item["error"], str(failure.exception))
            self.assertIsNone(item["manifest"])

            self.assertEqual(release["action"], "release")
            distributed_runtime.handle(execsnap, None, release, directory)
            released = distributed_runtime.report(execsnap, release, directory)
            self.assertEqual(released["state"], "released")
            self.assertEqual(self.heartbeat("a", checkpoint_reports=[released])["checkpoints"], [])
            send.assert_not_called()

    def test_deadline_aborts_and_late_prepare_cannot_commit(self):
        group, commands = self.prepare()
        self.now += 16
        self.ack("a", commands["a"], "prepared", artifact=self.artifact(commands["a"]))
        self.ack("b", commands["b"], "prepared", artifact=self.artifact(commands["b"]))
        item = self.coordinator.checkpoints.get(group["id"])
        self.assertEqual(item["state"], "aborted")
        self.assertIsNone(item["manifest"])

    def test_idempotency_and_overlapping_barriers(self):
        first = self.create()
        self.assertEqual(self.create()["id"], first["id"])
        with self.assertRaises(Conflict):
            self.create("another")
        with self.assertRaises(Conflict):
            self.coordinator.checkpoints.create("batch", [self.jobs["a"]], "batch", timeout=15)

    def test_owner_fence_aborts_barrier(self):
        group = self.create()
        self.coordinator.fence(self.jobs["a"], True)
        item = self.coordinator.checkpoints.get(group["id"])
        self.assertEqual(item["state"], "aborted")
        member = next(member for member in item["members"] if member["job"] == self.jobs["a"])
        self.assertFalse(member["active"])

    def test_restart_recovers_decision_and_prepared_participants(self):
        group, commands = self.prepare()
        self.ack("a", commands["a"], "prepared", artifact=self.artifact(commands["a"]))
        self.coordinator = Coordinator(self.database, lease_seconds=20, clock=lambda: self.now)
        self.assertEqual(self.coordinator.checkpoints.get(group["id"])["state"], "capturing")
        self.ack("b", commands["b"], "prepared", artifact=self.artifact(commands["b"]))
        self.assertEqual(self.coordinator.checkpoints.get(group["id"])["state"], "committed")

    def test_foreign_checkpoint_report_is_rejected(self):
        group = self.create()
        command = self.commands()["a"]
        with self.assertRaises(Conflict):
            self.ack("b", command, "frozen")
        self.assertEqual(self.coordinator.checkpoints.get(group["id"])["state"], "freezing")

    def test_early_release_and_preparation_are_rejected(self):
        group = self.create()
        command = self.commands()["a"]
        with self.assertRaises(Conflict):
            self.ack("a", command, "released")
        with self.assertRaises(Conflict):
            self.ack("a", command, "prepared", artifact=self.artifact(command))
        self.assertIsNone(self.coordinator.checkpoints.get(group["id"])["manifest"])

    def test_artifact_cannot_change_after_preparation(self):
        group, commands = self.prepare()
        value = self.artifact(commands["a"])
        self.ack("a", commands["a"], "prepared", artifact=value)
        with self.assertRaises(Conflict):
            self.ack("a", commands["a"], "prepared", artifact={**value, "object": "e" * 64})

    def test_node_expiry_aborts_without_reassigning(self):
        group = self.create()
        self.now += 21
        item = self.coordinator.checkpoints.get(group["id"])
        self.assertEqual(item["state"], "aborted")
        self.assertIsNone(item["manifest"])
        self.assertTrue(all(job["state"] == "unknown" for job in self.coordinator.list_jobs()))

    def test_cancel_participant_aborts_group(self):
        group = self.create()
        self.coordinator.cancel(self.jobs["a"])
        self.assertEqual(self.coordinator.checkpoints.get(group["id"])["state"], "aborted")


    def test_committed_manifest_cannot_be_aborted(self):
        group, commands = self.prepare()
        for node, command in commands.items():
            self.ack(node, command, "prepared", artifact=self.artifact(command))
        before = self.coordinator.checkpoints.get(group["id"])["manifest_hash"]
        with self.assertRaises(Conflict):
            self.coordinator.checkpoints.abort(group["id"])
        self.assertEqual(self.coordinator.checkpoints.get(group["id"])["manifest_hash"], before)


    def test_missing_participant_cannot_produce_a_partial_manifest(self):
        group, commands = self.prepare()
        with self.coordinator.transaction() as connection:
            connection.execute("DELETE FROM jobs WHERE id=?", (self.jobs["b"],))
        self.ack("a", commands["a"], "prepared", artifact=self.artifact(commands["a"]))
        item = self.coordinator.checkpoints.get(group["id"])
        self.assertEqual(item["state"], "aborted")
        self.assertIsNone(item["manifest"])
