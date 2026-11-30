"""Real three-process etcd quorum test; no CRIU or independent-host claim."""
import json
import base64
import argparse
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from replicated_coordinator import EtcdStore, ReplicatedCoordinator, Unavailable, MANIFEST
from replicated_admin import export_database, import_database


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native-recovery', action='store_true')
    parser.add_argument('--stress-rounds', type=int, default=0)
    args = parser.parse_args()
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
            large = EtcdStore(clients[0], '/execsnap/test/large')
            payload = b'x' * (2 * 1024 * 1024) + b'end'
            large.publish(0, payload)
            revision, recovered = large.read()
            assert recovered == payload
            large.publish(revision, payload + b'changed')
            assert large.read()[1] == payload + b'changed'
            head = large.rpc('range', {'key': large.key})['kvs'][0]['value']
            digest = json.loads(base64.b64decode(head)[len(MANIFEST):])['chunks'][0]
            large.rpc('put', {'key': large.chunk_key(digest), 'value': base64.b64encode(b'corrupt').decode()})
            try:
                large.read()
            except Unavailable:
                pass
            else:
                raise AssertionError('corrupt state chunk accepted')
            print('PASS: multi-megabyte chunked state and reconstruction', flush=True)
            if args.native_recovery:
                subprocess.run([sys.executable, str(Path(__file__).with_name('linux_coordination_smoke.py')),
                                '--recovery-test', '--etcd-endpoint', clients[0]], check=True, timeout=600)
            with replicas[0].operation(initialize=True):
                pass
            if args.stress_rounds:
                started = time.monotonic()
                def worker(index):
                    conflicts = 0
                    for number in range(args.stress_rounds):
                        key = f'stress-{index}-{number}'
                        deadline = time.monotonic() + 60
                        while True:
                            try:
                                with replicas[index].operation() as c:
                                    job = c.submit({'snapshot':'base','identity':'a'*64,'run':key}, key)
                                    c.cancel(job['id'])
                                break
                            except Unavailable:
                                conflicts += 1
                                if time.monotonic() >= deadline:
                                    raise
                                time.sleep(.01 * (index + 1))
                    return conflicts
                with ThreadPoolExecutor(max_workers=3) as pool:
                    conflicts = sum(pool.map(worker, range(3)))
                with replicas[0].operation() as c:
                    jobs = c.list_jobs()
                    assert len(jobs) == 3 * args.stress_rounds
                    assert all(job['state'] == 'cancelled' for job in jobs)
                print(json.dumps({'ha_stress_commits': len(jobs), 'conflict_retries': conflicts,
                                  'elapsed_seconds': time.monotonic() - started}), flush=True)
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
                        assert next(j for j in c.list_jobs() if j['id'] == job['id'])['state'] == 'queued'
                    break
                except Unavailable:
                    if time.monotonic() >= deadline:
                        raise
            backup_path = root / 'coordinator-backup.db'
            identity = export_database(stores[survivors[0]], backup_path)
            recovered_store = EtcdStore(clients[survivors[0]], '/execsnap/test/recovered')
            assert import_database(recovered_store, backup_path) == identity
            with ReplicatedCoordinator(recovered_store).operation() as c:
                assert c.cluster_id() == identity
                assert c.submit(request, 'key')['id'] == job['id']
            print('PASS: live replicated backup, offline import, identity and request-key recovery', flush=True)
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
