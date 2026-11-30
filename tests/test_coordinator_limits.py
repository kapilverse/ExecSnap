"""Bound idle connections and recover capacity after disconnects."""
import socket
import threading
import unittest
import time
from http.server import BaseHTTPRequestHandler
from coordinator_api import CoordinatorServer


class ConnectionLimitTests(unittest.TestCase):
    def test_total_deadline_closes_a_slow_drip_client(self):
        completed = threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def handle(self):
                try:
                    while self.request.recv(1):
                        pass
                except OSError:
                    pass  # Windows reports shutdown as connection abort.
                finally:
                    completed.set()
        server = CoordinatorServer(('127.0.0.1', 0), Handler, request_deadline=.2)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with socket.create_connection(server.server_address, timeout=2) as client:
                for _ in range(20):
                    if completed.is_set():
                        break
                    try:
                        client.sendall(b'x')
                    except OSError:
                        break
                    time.sleep(.03)
                self.assertTrue(completed.wait(2))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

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
