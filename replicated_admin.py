"""Offline SQLite migration and verified replicated coordinator backups.

Stop all API replicas before migration or restore. Import only into a new key;
active or unresolved execution ownership is rejected rather than cleared.
"""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile

from coordinator_backup import backup
from replicated_coordinator import EtcdStore, FORMAT, Unavailable
from execsnap_service import load_token


def validate(path, *, quiescent=False):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as c:
        if c.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('database integrity check failed')
        identity = c.execute("SELECT value FROM cluster_config WHERE key='id'").fetchone()
        if not identity or not identity[0]:
            raise ValueError('missing cluster identity')
        if quiescent:
            if c.execute("SELECT 1 FROM jobs WHERE state NOT IN ('queued','completed','failed','cancelled') LIMIT 1").fetchone():
                raise ValueError('active or unresolved jobs must be stopped and reconciled first')
            if c.execute('SELECT 1 FROM checkpoint_members WHERE active=1 LIMIT 1').fetchone():
                raise ValueError('checkpoint barriers must be released first')
            if c.execute("SELECT 1 FROM recovery_sets WHERE state NOT IN ('completed','failed','aborted') LIMIT 1").fetchone():
                raise ValueError('recovery operations must be reconciled first')
        return identity[0]


def import_database(store, source):
    revision, payload = store.read()
    if revision or payload is not None:
        raise ValueError('destination authority must be empty')
    with tempfile.TemporaryDirectory(prefix='execsnap-import-') as temporary:
        path = Path(temporary) / 'state.db'
        backup(source, path)
        identity = validate(path, quiescent=True)
        store.publish(0, FORMAT + path.read_bytes())
    return identity


def export_database(store, destination):
    revision, payload = store.read()
    if not revision or payload is None or not payload.startswith(FORMAT):
        raise Unavailable('missing or unsupported replicated state')
    with tempfile.TemporaryDirectory(prefix='execsnap-export-') as temporary:
        path = Path(temporary) / 'state.db'
        path.write_bytes(payload[len(FORMAT):])
        identity = validate(path)
        backup(path, destination)
    return identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('export', 'import'))
    parser.add_argument('database', type=Path)
    parser.add_argument('--endpoint', required=True)
    parser.add_argument('--state-key', default='/execsnap/v1/state')
    parser.add_argument('--ca')
    parser.add_argument('--cert')
    parser.add_argument('--private-key')
    parser.add_argument('--token-file', type=Path)
    parser.add_argument('--confirm-coordinators-stopped', action='store_true')
    args = parser.parse_args()
    if args.action == 'import' and not args.confirm_coordinators_stopped:
        parser.error('offline import requires --confirm-coordinators-stopped')
    os.umask(0o077)
    store = EtcdStore(args.endpoint, args.state_key, ca=args.ca, cert=args.cert,
                      private_key=args.private_key,
                      token_file=args.token_file)
    action = export_database if args.action == 'export' else import_database
    print('Verified cluster:', action(store, args.database))


if __name__ == '__main__':
    main()
