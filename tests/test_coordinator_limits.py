"""Bound idle connections and recover capacity after disconnects."""
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from coordinator_api import CoordinatorServer


class ConnectionLimitTests(unittest.TestCase):
    def test_idle_client_saturates_then_disconnect_recovers_capacity(self):
        entered = threading.Event()
        completed = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def handle(self):
                entered.set()
                self.request.recv(1)
                completed.set()

        server = CoordinatorServer(('127.0.0.1', 0), Handler, max_connections=1)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        first = None
        try:
            first = socket.create_connection(server.server_address, timeout=2)
            self.assertTrue(entered.wait(2))
            with socket.create_connection(server.server_address, timeout=2) as excess:
                self.assertEqual(excess.recv(1), b'')
            first.close()
            first = None
            self.assertTrue(completed.wait(2))
            # Acquiring the semaphore waits for worker cleanup, avoiding a
            # timing assumption between handler completion and slot release.
            self.assertTrue(server.request_slots.acquire(timeout=2))
            server.request_slots.release()
            entered.clear()
            with socket.create_connection(server.server_address, timeout=2):
                self.assertTrue(entered.wait(2))
        finally:
            if first is not None:
                first.close()
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_invalid_limit_rejected(self):
        for value in (0, -1, 4097, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                CoordinatorServer(('127.0.0.1', 0), BaseHTTPRequestHandler,
                                  max_connections=value)
