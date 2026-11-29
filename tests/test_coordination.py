from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

from coordination import Coordinator, Conflict
from coordinator_api import APIError, Client, make_handler

TOKEN = "n" * 48
IDENTITY = "a" * 64


class CoordinationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.database = Path(tmp.name) / "cluster.db"
        self.now = 1000
        self.coordinator = Coordinator(self.database, lease_seconds=10, clock=lambda: self.now)
        self.coordinator.add_node("node-a", TOKEN, 1, {"zone": "east"})
        self.coordinator.add_node("node-b", "b" * 48, 1, {"zone": "west"})

    def request(self, run="run-a", **extra):
        return {"snapshot": "base", "identity": IDENTITY, "run": run, **extra}

    def heartbeat(self, node="node-a", reports=None, session=None, catalog=None):
        return self.coordinator.heartbeat(node, {"session": session or node, "boot": "boot-" + node,
                                                "catalog": {"base": IDENTITY} if catalog is None else catalog,
                                                "reports": reports or []})

    def test_simultaneous_nodes_claim_only_one_owner(self):
        self.coordinator.submit(self.request(), "same")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.heartbeat, ("node-a", "node-b")))
        jobs = [job for response in results for job in response["jobs"]]
        self.assertEqual(len(jobs), 1)
        self.assertIn(jobs[0]["node"], ("node-a", "node-b"))

    def test_idempotency_and_unique_run_name(self):
        first = self.coordinator.submit(self.request(), "same")
        second = self.coordinator.submit(self.request(), "same")
        self.assertEqual(first["id"], second["id"])
        with self.assertRaises(Conflict):
            self.coordinator.submit(self.request(run="different"), "same")
        with self.assertRaises(Conflict):
            self.coordinator.submit(self.request(), "another-key")

    def test_capacity_labels_and_catalog_are_enforced(self):
        self.coordinator.submit(self.request(labels={"zone": "west"}), "first")
        self.assertFalse(self.heartbeat()["jobs"])
        self.assertFalse(self.heartbeat("node-b", catalog={"base": "b" * 64})["jobs"])
        assigned = self.heartbeat("node-b")["jobs"]
        self.assertEqual(len(assigned), 1)
        self.coordinator.submit(self.request("run-b"), "second")
        self.assertEqual(len(self.heartbeat("node-b")["jobs"]), 1)

    def test_partition_preserves_uncertain_ownership(self):
        self.coordinator.submit(self.request(), "first")
        owned = self.heartbeat()["jobs"][0]
        self.now += 11
        self.assertFalse(self.heartbeat("node-b")["jobs"])
        item = self.coordinator.list_jobs()[0]
        self.assertEqual((item["state"], item["node"], item["fence"]), ("unknown", "node-a", owned["fence"]))
        with self.assertRaises(Conflict):
            self.heartbeat(session="replacement-session")

    def test_foreign_report_cannot_change_ownership(self):
        self.coordinator.submit(self.request(), "first")
        job = self.heartbeat()["jobs"][0]
        with self.assertRaises(Conflict):
            self.heartbeat("node-b", reports=[{"id": job["id"], "fence": job["fence"], "state": "completed"}])
        self.assertEqual(self.coordinator.list_jobs()[0]["state"], "assigned")

    def test_cancel_waits_for_owner_stop_confirmation(self):
        self.coordinator.submit(self.request(), "first")
        job = self.heartbeat()["jobs"][0]
        self.coordinator.cancel(job["id"])
        item = self.heartbeat()["jobs"][0]
        self.assertTrue(item["stop_requested"])
        self.assertEqual(item["state"], "stopping")
        self.heartbeat(reports=[{"id": job["id"], "fence": job["fence"], "state": "completed"}])
        self.assertEqual(self.coordinator.list_jobs()[0]["state"], "cancelled")
        states = [event["state"] for event in self.coordinator.history(job["id"])]
        self.assertEqual(states, ["queued", "assigned", "stopping", "cancelled"])

    def test_fence_requires_confirmation_and_rejects_stale_owner(self):
        self.coordinator.submit(self.request(), "first")
        job = self.heartbeat()["jobs"][0]
        with self.assertRaises(ValueError):
            self.coordinator.fence(job["id"], False)
        self.coordinator.fence(job["id"], True)
        with self.assertRaises(Conflict):
            self.heartbeat(reports=[{"id": job["id"], "fence": job["fence"], "state": "running"}])
        self.assertEqual(self.coordinator.list_jobs()[0]["state"], "failed")
        self.assertFalse(self.heartbeat(session="replacement-session")["jobs"])

    def test_restart_retains_assignment_and_generation(self):
        self.coordinator.submit(self.request(), "first")
        job = self.heartbeat()["jobs"][0]
        old_cluster = self.coordinator.cluster_id()
        self.coordinator = Coordinator(self.database, lease_seconds=10, clock=lambda: self.now)
        self.assertEqual(old_cluster, self.coordinator.cluster_id())
        recovered = self.heartbeat()["jobs"][0]
        self.assertEqual(job["id"], recovered["id"])
        self.assertEqual(job["fence"], recovered["fence"])

    def test_drain_stops_new_assignments_and_preserves_existing(self):
        self.coordinator.enable("node-a", False)
        self.coordinator.submit(self.request(), "first")
        self.assertFalse(self.heartbeat()["jobs"])
        self.coordinator.enable("node-a", True)
        self.assertEqual(len(self.heartbeat()["jobs"]), 1)

    def test_invalid_inputs_do_not_modify_store(self):
        for value in (-1, True, 129):
            with self.assertRaises(ValueError):
                self.coordinator.add_node("bad", TOKEN, value, {})
        with self.assertRaises(ValueError):
            self.coordinator.submit(self.request(identity="bad"), "first")
        self.assertEqual(self.coordinator.list_jobs(), [])

    def test_completed_execution_cannot_reopen(self):
        self.coordinator.submit(self.request(), "first")
        job = self.heartbeat()["jobs"][0]
        self.heartbeat(reports=[{"id": job["id"], "fence": job["fence"], "state": "completed"}])
        with self.assertRaises(Conflict):
            self.heartbeat(reports=[{"id": job["id"], "fence": job["fence"], "state": "running"}])


class CoordinatorHTTPTests(unittest.TestCase):
    def test_readiness_reports_database_failure_separately_from_liveness(self):
        from unittest.mock import patch
        import sqlite3
        from urllib.error import HTTPError
        from urllib.request import urlopen
        with urlopen(self.url + '/readyz', timeout=2) as response:
            self.assertEqual(json.load(response)['status'], 'ready')
        with patch.object(self.coordinator, 'connect', side_effect=sqlite3.DatabaseError('unavailable')):
            with self.assertRaises(HTTPError) as failure:
                urlopen(self.url + '/readyz', timeout=2)
            self.assertEqual(failure.exception.code, 503)
            with urlopen(self.url + '/healthz', timeout=2) as response:
                self.assertEqual(json.load(response)['status'], 'ok')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.coordinator = Coordinator(Path(tmp.name) / "cluster.db")
        self.coordinator.add_node("node-a", TOKEN, 1, {})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.coordinator, "a" * 48))
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close(), thread.join()))
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def test_node_token_is_scoped_and_admin_auth_is_required(self):
        agent = Client(self.url, TOKEN)
        with self.assertRaises(APIError) as failure:
            agent.request("GET", "/v1/jobs")
        self.assertEqual(failure.exception.status, 401)
        with self.assertRaises(APIError) as failure:
            agent.request("POST", "/v1/nodes/node-b/heartbeat", {})
        self.assertEqual(failure.exception.status, 401)
        response = agent.request("POST", "/v1/nodes/node-a/heartbeat",
                                 {"session": "one", "boot": "boot", "catalog": {}, "reports": []})
        self.assertEqual(response["jobs"], [])
        listing = Client(self.url, "a" * 48).request("GET", "/v1/nodes")
        self.assertNotIn("token_hash", json.dumps(listing))
        self.assertNotIn(TOKEN, json.dumps(listing))

    def test_unencrypted_remote_origin_is_rejected(self):
        with self.assertRaises(ValueError):
            Client("http://example.org", TOKEN)
        Client("https://example.org", TOKEN)

    def test_conflicting_http_retry_returns_409(self):
        admin = Client(self.url, "a" * 48)
        request = {"snapshot": "base", "identity": IDENTITY, "run": "first"}
        admin.request("POST", "/v1/jobs", {"request": request, "key": "one"})
        with self.assertRaises(APIError) as failure:
            admin.request("POST", "/v1/jobs", {"request": {**request, "run": "other"}, "key": "one"})
        self.assertEqual(failure.exception.status, 409)

    def test_request_lookup_is_admin_only_and_does_not_submit_missing_jobs(self):
        admin = Client(self.url, 'a' * 48)
        self.assertEqual(admin.request('GET', '/v1/requests/jobs/missing'), {'resource': None})
        self.assertEqual(self.coordinator.list_jobs(), [])
        created = admin.request('POST', '/v1/jobs', {'request': {
            'snapshot': 'base', 'identity': IDENTITY, 'run': 'lookup'}, 'key': 'lookup'})
        self.assertEqual(admin.request('GET', '/v1/requests/jobs/lookup')['resource']['id'], created['id'])
        with self.assertRaises(APIError) as failure:
            Client(self.url, TOKEN).request('GET', '/v1/requests/jobs/lookup')
        self.assertEqual(failure.exception.status, 401)


    def test_administrative_cli_round_trip(self):
        import os
        import subprocess
        import sys
        import execsnap
        root = self.coordinator.database.parent
        token = root / "admin.token"
        token.write_text("a" * 48)
        token.chmod(0o600)
        store = root / "store"
        refs = store / "refs"
        refs.mkdir(parents=True)
        (refs / "base").write_text(json.dumps(
            {"object": "a" * 64, "files_object": "b" * 64, "files_source": "/srv/app",
             "migration_profile": {"version": 1}}))
        def cli(action, *arguments):
            result = subprocess.run([sys.executable, str(Path(execsnap.__file__)), action, *arguments,
                                     "--url", self.url, "--token-file", str(token)],
                                    env=dict(os.environ, EXECSNAP_STORE=str(store)),
                                    capture_output=True, text=True, check=True)
            return json.loads(result.stdout)
        created = cli("cluster-node-add", "cli-node", "--node-token-file", str(root / "node.token"))
        self.assertEqual(created["enrolled"], "cli-node")
        self.assertEqual(cli("cluster-node-add", "cli-node", "--node-token-file", str(root / "node.token")), created)
        submitted = cli("cluster-submit", "base", "cli-run")
        self.assertEqual(cli("cluster-submit", "base", "cli-run")["id"], submitted["id"])
        cli("cluster-cancel", submitted["id"])
        self.assertEqual(cli("cluster-jobs")["jobs"][0]["state"], "cancelled")


    def test_checkpoint_cli_exports_only_a_committed_manifest(self):
        import os
        import subprocess
        import sys
        import execsnap
        root = self.coordinator.database.parent
        token = root / "admin.token"
        token.write_text("a" * 48)
        token.chmod(0o600)
        self.coordinator.add_node("node-b", "b" * 48, 1, {})
        jobs, owned = [], {}
        for node in ("node-a", "node-b"):
            job = self.coordinator.submit(
                {"snapshot": "base", "identity": IDENTITY, "run": node, "node": node}, node)
            jobs.append(job["id"])
            body = {"session": node, "boot": node, "catalog": {"base": IDENTITY}, "reports": []}
            member = self.coordinator.heartbeat(node, body)["jobs"][0]
            owned[node] = body
            self.coordinator.heartbeat(node, {**body, "reports": [
                {"id": member["id"], "fence": member["fence"], "state": "running"}]})
        def cli(action, *arguments, check=True):
            return subprocess.run([sys.executable, str(Path(execsnap.__file__)), action, *arguments,
                                   "--url", self.url, "--token-file", str(token)],
                                  env=dict(os.environ, EXECSNAP_STORE=str(root / "admin-store")),
                                  capture_output=True, text=True, check=check)
        created = json.loads(cli("cluster-checkpoint", "batch", *jobs).stdout)
        manifest = root / "manifest.json"
        failed = cli("cluster-checkpoint-manifest", created["id"], "--output", str(manifest), check=False)
        self.assertEqual(failed.returncode, 1)
        self.assertFalse(manifest.exists())
        commands = {}
        for node, body in owned.items():
            commands[node] = self.coordinator.heartbeat(node, body)["checkpoints"][0]
        for node, command in commands.items():
            report = {field: command[field] for field in ("checkpoint", "job", "fence")}
            self.coordinator.heartbeat(node, {**owned[node], "checkpoint_reports": [{**report, "state": "frozen"}]})
        for node, command in commands.items():
            report = {field: command[field] for field in ("checkpoint", "job", "fence")}
            self.coordinator.heartbeat(node, {**owned[node], "checkpoint_reports": [{
                **report, "state": "prepared", "artifact": {
                    "snapshot": command["snapshot"], "object": "b" * 64, "files_object": "c" * 64}}]})
        exported = json.loads(cli("cluster-checkpoint-manifest", created["id"], "--output", str(manifest)).stdout)
        self.assertEqual(json.loads(manifest.read_text()), exported)
        self.assertEqual(len(exported["manifest"]["participants"]), 2)
        original = manifest.read_bytes()
        self.assertEqual(cli("cluster-checkpoint-manifest", created["id"], "--output", str(manifest), check=False).returncode, 1)
        self.assertEqual(manifest.read_bytes(), original)
