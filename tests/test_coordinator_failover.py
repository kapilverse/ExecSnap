"""Exercise process failover using the same local SQLite database and lock."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from coordinator_api import Client


class CoordinatorFailoverTests(unittest.TestCase):
    def test_standby_waits_for_owner_and_recovers_committed_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            token = root / 'token'
            token.write_text('a' * 48)
            token.chmod(0o600)
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                port = listener.getsockname()[1]
            script = Path(__file__).resolve().parents[1] / 'coordinator_api.py'
            command = [sys.executable, str(script), '--database', str(root / 'control.db'),
                       '--token-file', str(token), '--port', str(port)]
            client = Client(f'http://127.0.0.1:{port}', 'a' * 48, timeout=.5)
            processes = []

            def wait(action, timeout=15):
                end = time.monotonic() + timeout
                while time.monotonic() < end:
                    try:
                        return action()
                    except (OSError, RuntimeError):
                        time.sleep(.05)
                self.fail('coordinator did not become available')

            try:
                primary = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                processes.append(primary)
                cluster = wait(lambda: client.request('GET', '/v1/nodes'))['cluster']
                request = {'snapshot': 'base', 'identity': 'b' * 64, 'run': 'run-a'}
                job = client.request('POST', '/v1/jobs', {'request': request, 'key': 'request-a'})
                standby = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                processes.append(standby)
                time.sleep(.5)
                self.assertIsNone(standby.poll(), 'standby must wait for the owner lock')
                primary.kill()
                primary.wait(timeout=5)
                def recovered():
                    value = client.request('GET', '/v1/jobs')
                    if not value['jobs']:
                        raise RuntimeError('missing committed job')
                    return value
                value = wait(recovered)
                self.assertEqual(value['cluster'], cluster)
                self.assertEqual(value['jobs'][0]['id'], job['id'])
                self.assertEqual(client.request('POST', '/v1/jobs', {'request': request, 'key': 'request-a'})['id'], job['id'])
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
