"""Bounded coordinator state replicated through etcd revision transactions.

Every API operation runs on a private SQLite copy. Only a successful compare
and swap publishes its result. Local files are never an authority or fallback.
"""
import base64
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import ssl
import tempfile
from urllib.request import Request, build_opener, HTTPSHandler, HTTPRedirectHandler
from urllib.parse import urlsplit
from urllib.error import URLError

from coordination import Coordinator

LIMIT = 768 * 1024
FORMAT = b'ExecSnap-HA-v1\n'


class Unavailable(sqlite3.OperationalError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class EtcdStore:
    def __init__(self, endpoint, key, *, ca=None, cert=None, private_key=None, token=None):
        parts = urlsplit(endpoint)
        if (parts.scheme not in ('http', 'https') or not parts.hostname
                or parts.username or parts.password or parts.query or parts.fragment
                or parts.path not in ('', '/')):
            raise ValueError('etcd endpoint must be an HTTP(S) origin')
        if parts.scheme == 'http' and parts.hostname not in ('localhost', '127.0.0.1', '::1'):
            raise ValueError('remote etcd requires TLS')
        if bool(cert) != bool(private_key):
            raise ValueError('supply both etcd certificate and key')
        context = ssl.create_default_context(cafile=ca)
        if cert:
            context.load_cert_chain(cert, private_key)
        self.opener = build_opener(NoRedirect(), HTTPSHandler(context=context))
        self.endpoint = endpoint.rstrip('/')
        self.token = token
        self.key = base64.b64encode(key.encode()).decode()

    def rpc(self, path, body):
        headers = {'Content-Type': 'application/json'}
        if self.token:
            headers['Authorization'] = self.token
        request = Request(self.endpoint + '/v3/kv/' + path,
                          data=json.dumps(body).encode(),
                          headers=headers)
        try:
            with self.opener.open(request, timeout=5) as response:
                data = response.read(2 * LIMIT + 1)
            if len(data) > 2 * LIMIT:
                raise ValueError('oversize etcd response')
            value = json.loads(data)
            if 'error' in value:
                raise ValueError('etcd rejected operation')
            return value
        except (OSError, URLError, ValueError) as exc:
            raise Unavailable('replicated coordinator authority unavailable') from exc

    def read(self):
        value = self.rpc('range', {'key': self.key, 'serializable': False})
        rows = value.get('kvs', [])
        if not rows:
            return 0, None
        try:
            payload = base64.b64decode(rows[0]['value'], validate=True)
            if len(payload) > LIMIT:
                raise ValueError('state limit exceeded')
            return int(rows[0]['mod_revision']), payload
        except (ValueError, KeyError) as exc:
            raise Unavailable('invalid replicated state') from exc

    def publish(self, revision, payload):
        if len(payload) > LIMIT:
            raise Unavailable('coordinator state capacity exceeded; no change committed')
        result = self.rpc('txn', {
            'compare': [{'key': self.key, 'target': 'MOD', 'result': 'EQUAL',
                         'mod_revision': str(revision)}],
            'success': [{'request_put': {'key': self.key,
                         'value': base64.b64encode(payload).decode()}}],
            'failure': []})
        if result.get('succeeded') is not True:
            raise Unavailable('coordinator state changed; reconcile and retry request')


class ReplicatedCoordinator:
    def __init__(self, store, lease_seconds=20):
        self.store, self.lease_seconds = store, lease_seconds

    @contextmanager
    def operation(self, *, initialize=False):
        revision, payload = self.store.read()
        if payload is None and not initialize:
            raise Unavailable('replicated state missing; explicit bootstrap required')
        if payload is not None and initialize:
            raise ValueError('replicated state already exists')
        with tempfile.TemporaryDirectory(prefix='execsnap-authority-') as temporary:
            path = Path(temporary) / 'state.db'
            if payload is not None:
                if not payload.startswith(FORMAT):
                    raise Unavailable('unsupported replicated state format')
                path.write_bytes(payload[len(FORMAT):])
            coordinator = Coordinator(path, lease_seconds=self.lease_seconds)
            yield coordinator
            # All operation connections have closed; consolidate WAL before
            # publishing. No response may escape before this CAS completes.
            with coordinator.connect() as connection:
                connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise Unavailable('invalid coordinator state')
            self.store.publish(revision, FORMAT + path.read_bytes())

    def ready(self):
        revision, payload = self.store.read()
        if not revision or payload is None or not payload.startswith(FORMAT):
            raise Unavailable('replicated state missing')
