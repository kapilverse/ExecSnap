import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import execsnap_service


class ServiceTests(unittest.TestCase):
    def start_api(self, temporary):
        settings = execsnap_service.Settings(Path(temporary) / "store", Path(temporary) / "token",
                                             Path(temporary) / "control.db")
        previous_root = execsnap_service.execsnap.ROOT
        execsnap_service.execsnap.ROOT = settings.store
        operations = execsnap_service.OperationStore(settings.database)
        worker = execsnap_service.OperationWorker(operations)
        server = ThreadingHTTPServer(("127.0.0.1", 0), execsnap_service.make_handler(settings, operations, worker, "t" * 32))
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        def stop():
            server.shutdown(); server.server_close(); thread.join(timeout=2)
            execsnap_service.execsnap.ROOT = previous_root
        self.addCleanup(stop)
        return f"http://127.0.0.1:{server.server_port}", operations

    def test_operation_ledger_persists_and_marks_interrupted_work_failed(self):
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "control.db"
            store = execsnap_service.OperationStore(database)
            operation_id, _ = store.create("verify", {"kind": "verify", "snapshot": "base"})
            store.transition(operation_id, "running")
            api_view = execsnap_service.OperationStore(database, recover_running=False)
            self.assertEqual(api_view.get(operation_id)["state"], "running")
            reopened = execsnap_service.OperationStore(database)
            item = reopened.get(operation_id)
            self.assertEqual(item["state"], "failed")
            self.assertIn("restarted", item["error"])

    def test_operation_ledger_records_successful_result(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = execsnap_service.OperationStore(Path(temporary) / "control.db")
            operation_id, _ = store.create("fsck", {"kind": "fsck"})
            store.transition(operation_id, "running")
            store.transition(operation_id, "succeeded", result={"ok": True})
            item = store.get(operation_id)
            self.assertEqual(item["state"], "succeeded")
            self.assertEqual(item["result"], {"ok": True})

    def test_idempotency_key_reuses_only_the_same_operation(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = execsnap_service.OperationStore(Path(temporary) / "control.db")
            first, created = store.create("fsck", {"kind": "fsck"}, idempotency_key="request-1")
            repeated, reused = store.create("fsck", {"kind": "fsck"}, idempotency_key="request-1")
            self.assertTrue(created)
            self.assertFalse(reused)
            self.assertEqual(first, repeated)
            with self.assertRaisesRegex(ValueError, "different"):
                store.create("verify", {"kind": "verify", "snapshot": "base"}, idempotency_key="request-1")

    def test_concurrent_retries_create_only_one_durable_operation(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = execsnap_service.OperationStore(Path(temporary) / "control.db")
            def submit():
                return store.create("fsck", {"kind": "fsck"}, idempotency_key="same-client-retry")
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda _: submit(), range(16)))
            self.assertEqual(len({item[0] for item in results}), 1)
            self.assertEqual(sum(created for _, created in results), 1)

    def test_worker_persists_engine_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = execsnap_service.OperationStore(Path(temporary) / "control.db")
            operation_id, _ = store.create("verify", {"kind": "verify", "snapshot": "missing"})
            with patch.object(execsnap_service.execsnap, "verify", side_effect=RuntimeError("CRIU unavailable")):
                with self.assertLogs(level="ERROR"):
                    execsnap_service.run_operation(store, operation_id, {"kind": "verify", "snapshot": "missing"})
            item = store.get(operation_id)
            self.assertEqual(item["state"], "failed")
            self.assertIn("CRIU unavailable", item["error"])

    def test_token_requires_private_file_and_minimum_length(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "token"
            path.write_text("a" * 32)
            os.chmod(path, 0o600)
            self.assertEqual(execsnap_service.load_token(path), "a" * 32)

    def test_token_rejects_short_value(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "token"
            path.write_text("short")
            os.chmod(path, 0o600)
            with self.assertRaisesRegex(RuntimeError, "32"):
                execsnap_service.load_token(path)

    def test_worker_runs_queued_operation_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = execsnap_service.OperationStore(Path(temporary) / "control.db")
            operation_id, _ = store.create("fsck", {"kind": "fsck"})
            with patch.object(execsnap_service, "run_operation") as run:
                worker = execsnap_service.OperationWorker(store)
                worker.queue.join()
            run.assert_called_once_with(store, operation_id, {"kind": "fsck"})

    def test_request_validation_rejects_unsafe_checkpoint(self):
        with self.assertRaisesRegex(ValueError, "PID"):
            execsnap_service.validate_request({"kind": "checkpoint", "name": "one", "pid": 1})
        with self.assertRaisesRegex(ValueError, "absolute"):
            execsnap_service.validate_request({"kind": "checkpoint", "name": "one", "pid": 55, "files": "relative"})

    def test_request_validation_accepts_supported_operation_shapes(self):
        for request in (
            {"kind": "verify", "snapshot": "base"}, {"kind": "fsck"},
            {"kind": "checkpoint", "name": "snap_1", "pid": 55, "files": "/srv/app"},
            {"kind": "restore", "name": "base", "sandbox": True},
            {"kind": "branch", "source": "base", "name": "copy"}, {"kind": "stop", "name": "run"},
        ):
            execsnap_service.validate_request(request)

    def test_metrics_include_operation_states_and_store_capacity(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = execsnap_service.OperationStore(Path(temporary) / "control.db")
            store.create("fsck", {"kind": "fsck"})
            metrics = execsnap_service.render_metrics(store, Path(temporary))
            self.assertIn('execsnap_operations{state="queued"} 1', metrics)
            self.assertIn('execsnap_operations{state="failed"} 0', metrics)
            self.assertIn('execsnap_store_bytes{kind="free"}', metrics)

    def test_terminal_retention_is_dry_run_until_explicitly_applied(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = execsnap_service.OperationStore(Path(temporary) / "control.db")
            operation_id, _ = store.create("fsck", {"kind": "fsck"})
            store.transition(operation_id, "running")
            store.transition(operation_id, "succeeded", result={"ok": True})
            candidates = store.prune_terminal(float("inf"), apply=False)
            self.assertEqual([item["id"] for item in candidates], [operation_id])
            self.assertIsNotNone(store.get(operation_id))
            store.prune_terminal(float("inf"), apply=True)
            self.assertIsNone(store.get(operation_id))

    def test_prune_request_requires_safe_retention_window(self):
        with self.assertRaisesRegex(ValueError, "retain_days"):
            execsnap_service.validate_request({"kind": "prune_operations", "retain_days": 0})
        execsnap_service.validate_request({"kind": "prune_operations", "retain_days": 30, "apply": False})

    def test_http_api_requires_token_and_completes_durable_operation(self):
        with tempfile.TemporaryDirectory() as temporary:
            url, operations = self.start_api(temporary)
            try:
                health = json.loads(urlopen(url + "/healthz").read())
            except URLError as exc:
                if getattr(exc.reason, "winerror", None) == 10013 or getattr(exc.reason, "errno", None) == 13:
                    self.skipTest("execution sandbox blocks loopback HTTP connections")
                raise
            self.assertEqual(health["status"], "ok")
            request = Request(url + "/v1/operations", data=b'{"kind":"fsck"}', method="POST",
                              headers={"Content-Type": "application/json"})
            with self.assertRaises(HTTPError) as rejected:
                urlopen(request)
            self.assertEqual(rejected.exception.code, 401)
            request.add_header("Authorization", "Bearer " + "t" * 32)
            accepted = json.loads(urlopen(request).read())
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                item = operations.get(accepted["id"])
                if item["state"] in ("succeeded", "failed"):
                    break
                time.sleep(0.01)
            self.assertEqual(operations.get(accepted["id"])["state"], "succeeded")


if __name__ == "__main__":
    unittest.main()
