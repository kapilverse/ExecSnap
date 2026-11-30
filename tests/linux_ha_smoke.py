"""Real three-process etcd quorum test; no CRIU or independent-host claim."""
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from replicated_coordinator import EtcdStore, ReplicatedCoordinator, Unavailable


def main():
    if not shutil.which('etcd'):
        raise SystemExit('install etcd before running this integration test')
    sockets = [socket.socket() for _ in range(6)]
    for sock in sockets:
        sock.bind(('127.0.0.1', 0))
    ports = [sock.getsockname()[1] for sock in sockets]
    for sock in sockets:
        sock.close()
    clients = [f'http://127.0.0.1:{p}' for p in ports[:3]]
    peers = [f'http://127.0.0.1:{p}' for p in ports[3:]]
    cluster = ','.join(f'n{i}={peers[i]}' for i in range(3))
    processes, logs = [], []
    with tempfile.TemporaryDirectory(prefix='execsnap-ha-') as temporary:
        root = Path(temporary)
        try:
            for i in range(3):
                log = open(root / f'{i}.log', 'wb')
                logs.append(log)
                processes.append(subprocess.Popen([
                    'etcd', '--name', f'n{i}', '--data-dir', str(root / str(i)),
                    '--listen-client-urls', clients[i], '--advertise-client-urls', clients[i],
                    '--listen-peer-urls', peers[i], '--initial-advertise-peer-urls', peers[i],
                    '--initial-cluster', cluster, '--initial-cluster-token', root.name],
                    stdout=log, stderr=log))
            stores = [EtcdStore(url, '/execsnap/test/state') for url in clients]
            deadline = time.monotonic() + 30
            while True:
                try:
                    for store in stores:
                        store.read()
                    break
                except Unavailable:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.2)
            replicas = [ReplicatedCoordinator(store) for store in stores]
            with replicas[0].operation(initialize=True):
                pass
            request = {'snapshot': 'base', 'identity': 'a' * 64, 'run': 'job'}
            with replicas[0].operation() as c:
                job = c.submit(request, 'key')
            # A paused replica's obsolete computation must not overwrite a
            # more recent commit, even if its process remains alive.
            try:
                with replicas[0].operation() as stale:
                    stale.cancel(job['id'])
                    with replicas[1].operation() as fresh:
                        fresh.add_node('node', 't' * 48, 1, {})
            except Unavailable:
                pass
            else:
                raise AssertionError('stale commit accepted')
            status = json.loads(subprocess.check_output([
                'etcdctl', '--endpoints=' + ','.join(clients),
                'endpoint', 'status', '-w', 'json']))
            leader = next(i for i, entry in enumerate(status)
                          if entry['Status']['header']['member_id'] == entry['Status']['leader'])
            survivors = [i for i in range(3) if i != leader]
            processes[leader].kill()
            processes[leader].wait(timeout=10)
            deadline = time.monotonic() + 20
            while True:
                try:
                    with replicas[survivors[0]].operation() as c:
                        assert c.submit(request, 'key')['id'] == job['id']
                        assert c.list_jobs()[0]['state'] == 'queued'
                    break
                except Unavailable:
                    if time.monotonic() >= deadline:
                        raise
            processes[survivors[0]].kill()
            processes[survivors[0]].wait(timeout=10)
            try:
                with replicas[survivors[1]].operation():
                    pass
            except Unavailable:
                pass
            else:
                raise AssertionError('minority accepted operation')
            print('PASS: real etcd replication, stale revision rejection, leader loss, idempotent retry, quorum-loss refusal')
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=10)
            for log in logs:
                log.close()


if __name__ == '__main__':
    main()
