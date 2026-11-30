"""Bounded coordinator state replicated through etcd revision transactions.

Every API operation runs on a private SQLite copy. Only a successful compare
and swap publishes its result. Local files are never an authority or fallback.
"""
import base64
from contextlib import contextmanager, closing
import json
import hashlib
from pathlib import Path
import sqlite3
import ssl
import tempfile
import time
import threading
import os
import stat
from urllib.request import Request, build_opener, HTTPSHandler, HTTPRedirectHandler
from urllib.parse import urlsplit
from urllib.error import URLError

from coordination import Coordinator

LIMIT = 768 * 1024
STATE_LIMIT = 32 * 1024 * 1024
CHUNK_SIZE = 256 * 1024
MANIFEST = b'ExecSnap-chunks-v1\n'
FORMAT = b'ExecSnap-HA-v1\n'


class Unavailable(sqlite3.OperationalError):
    pass


def load_etcd_token(path):
    """Read a protected simple/JWT token; reread on each RPC for rotation."""
    try:
        if Path(path).is_symlink():
            raise ValueError('symlink token file')
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(descriptor, 'r', encoding='ascii') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or (os.name == 'posix' and info.st_mode & 0o077):
                raise ValueError('unsafe token file')
            token = stream.read(8193).strip()
        if not token or len(token) > 8192 or any(c.isspace() for c in token):
            raise ValueError('invalid token')
        return token
    except (OSError, ValueError, UnicodeError) as exc:
        raise Unavailable('etcd credential file unavailable or unsafe') from exc


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class EtcdStore:
    def __init__(self, endpoint, key, *, ca=None, cert=None, private_key=None, token=None, token_file=None):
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
        if token is not None and token_file is not None:
            raise ValueError('choose a token or a token file')
        self.token_file = token_file
        self.key = base64.b64encode(key.encode()).decode()
        self.chunk_prefix = key.rstrip('/') + '/chunks/'

    def chunk_key(self, digest):
        return base64.b64encode((self.chunk_prefix + digest).encode()).decode()

    def rpc(self, path, body):
        headers = {'Content-Type': 'application/json'}
        token = load_etcd_token(self.token_file) if self.token_file else self.token
        if token:
            headers['Authorization'] = token
        request = Request(self.endpoint + '/v3/kv/' + path,
                          data=json.dumps(body).encode(),
                          headers=headers)
        try:
            with self.opener.open(request, timeout=5) as response:
                data = response.read(2 * LIMIT + 1)
            if len(data) > 2 * LIMIT:
                raise ValueError('oversize etcd response')
            value = json.loads(data)
            if not isinstance(value, dict) or 'error' in value:
                raise ValueError('etcd rejected operation')
            return value
        except (OSError, URLError, ValueError) as exc:
            raise Unavailable('replicated coordinator authority unavailable') from exc

    def read(self):
        deadline = time.monotonic() + 10
        value = self.rpc('range', {'key': self.key, 'serializable': False})
        rows = value.get('kvs', [])
        if not rows:
            return 0, None
        try:
            if not isinstance(rows, list) or len(rows) != 1:
                raise ValueError('invalid state response')
            payload = base64.b64decode(rows[0]['value'], validate=True)
            if len(payload) > LIMIT:
                raise ValueError('state limit exceeded')
            if payload.startswith(MANIFEST):
                manifest = json.loads(payload[len(MANIFEST):])
                size, chunks = manifest['size'], manifest['chunks']
                if (type(size) is not int or not 0 < size <= STATE_LIMIT
                        or not isinstance(chunks, list)
                        or len(chunks) != (size + CHUNK_SIZE - 1) // CHUNK_SIZE):
                    raise ValueError('invalid chunk manifest')
                pieces = []
                for index, digest in enumerate(chunks):
                    if time.monotonic() >= deadline:
                        raise Unavailable('authority read budget exhausted')
                    if not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
                        raise ValueError('invalid chunk identity')
                    found = self.rpc('range', {'key': self.chunk_key(digest), 'serializable': False}).get('kvs', [])
                    if len(found) != 1:
                        raise ValueError('missing replicated chunk')
                    piece = base64.b64decode(found[0]['value'], validate=True)
                    expected = min(CHUNK_SIZE, size - index * CHUNK_SIZE)
                    if len(piece) != expected or hashlib.sha256(piece).hexdigest() != digest:
                        raise ValueError('invalid replicated chunk')
                    pieces.append(piece)
                payload = b''.join(pieces)
            return int(rows[0]['mod_revision']), payload
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise Unavailable('invalid replicated state') from exc

    def publish(self, revision, payload):
        deadline = time.monotonic() + 10
        if not payload or len(payload) > STATE_LIMIT:
            raise Unavailable('coordinator state capacity exceeded; no change committed')
        chunks = []
        for start in range(0, len(payload), CHUNK_SIZE):
            if time.monotonic() >= deadline:
                raise Unavailable('authority publication budget exhausted; reconcile request')
            piece = payload[start:start + CHUNK_SIZE]
            digest = hashlib.sha256(piece).hexdigest()
            key = self.chunk_key(digest)
            # Immutable content addressing permits concurrent uploads without
            # exposing partial state. A crash leaves only unreachable chunks.
            result = self.rpc('txn', {
                'compare': [{'key': key, 'target': 'VERSION', 'result': 'EQUAL', 'version': '0'}],
                'success': [{'request_put': {'key': key, 'value': base64.b64encode(piece).decode()}}],
                'failure': [{'request_range': {'key': key}}]})
            if result.get('succeeded') is not True:
                try:
                    existing = result['responses'][0]['response_range']['kvs'][0]['value']
                    if base64.b64decode(existing, validate=True) != piece:
                        raise ValueError('chunk content mismatch')
                except (KeyError, IndexError, ValueError, TypeError) as exc:
                    raise Unavailable('replicated chunk conflict') from exc
            chunks.append(digest)
        payload = MANIFEST + json.dumps({'size': len(payload), 'chunks': chunks}, separators=(',', ':')).encode()
        if time.monotonic() >= deadline:
            raise Unavailable('authority publication budget exhausted; reconcile request')
        result = self.rpc('txn', {
            'compare': [{'key': self.key, 'target': 'MOD', 'result': 'EQUAL',
                         'mod_revision': str(revision)}],
            'success': [{'request_put': {'key': self.key,
                         'value': base64.b64encode(payload).decode()}}],
            'failure': []})
        if result.get('succeeded') is not True:
            raise Unavailable('coordinator state changed; reconcile and retry request')


class ReplicatedCoordinator:
    def __init__(self, store, lease_seconds=20, *, clock=time.time):
        self.store, self.lease_seconds = store, lease_seconds
        self.clock = clock
        self.operation_lock = threading.Lock()

    @contextmanager
    def operation(self, *, initialize=False):
        # Serialize work within one API replica so frequent polling cannot
        # repeatedly invalidate local agent heartbeats. Cross-replica safety
        # still comes exclusively from the authority's revision comparison.
        if not self.operation_lock.acquire(timeout=5):
            raise Unavailable('coordinator busy; retry request')
        try:
            with self._operation(initialize=initialize) as coordinator:
                yield coordinator
        finally:
            self.operation_lock.release()

    @contextmanager
    def _operation(self, *, initialize=False):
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
                # Existing authority must never be repaired by creating a new
                # cluster identity or missing ownership tables implicitly.
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as original:
                    required = {'cluster_config', 'nodes', 'jobs', 'events', 'checkpoint_sets',
                                'checkpoint_members', 'recovery_sets', 'recovery_members'}
                    tables = {row[0] for row in original.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if not required <= tables:
                        raise Unavailable('replicated database schema is incomplete')
                    identity = original.execute("SELECT value FROM cluster_config WHERE key='id'").fetchone()
                    if not identity or not identity[0]:
                        raise Unavailable('replicated cluster identity is missing')
            coordinator = Coordinator(path, lease_seconds=self.lease_seconds, clock=self.clock)
            yield coordinator
            # All operation connections have closed; consolidate WAL before
            # publishing. No response may escape before this CAS completes.
            with coordinator.connect() as connection:
                connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise Unavailable('invalid coordinator state')
            updated = FORMAT + path.read_bytes()
            if updated != payload:
                self.store.publish(revision, updated)

    def ready(self):
        revision, payload = self.store.read()
        if not revision or payload is None or not payload.startswith(FORMAT):
            raise Unavailable('replicated state missing')
