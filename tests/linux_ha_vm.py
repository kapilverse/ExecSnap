"""Three disposable QEMU guests: TLS etcd, leader partition/rejoin and quorum loss.

Run as root on Linux with KVM, qemu-img, qemu-system-x86_64, ip, openssl,
and an Ubuntu backing image already accepting the supplied SSH key.
All guest writes go to new overlays. Existing guest disks are never modified.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shlex
import socket
import subprocess
import tempfile
import time
import secrets


def run(*args, **kwargs):
    try:
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, check=True, **kwargs)
        return result.stdout
    except subprocess.CalledProcessError as exc:
        # Do not print the command line: authentication probes contain
        # disposable credentials. Preserve the actual diagnostic instead.
        raise RuntimeError(f'{args[0]} failed: {(exc.stdout + exc.stderr)[-4000:]}') from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True)
    parser.add_argument('--ssh-key', required=True)
    parser.add_argument('--etcd-bin-dir', help='verified local directory containing etcd and etcdctl')
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix='execsnap-ha-vm-', dir='/var/tmp'))
    print('Artifacts:', root, flush=True)
    bridge = 'eh' + root.name[-6:]
    processes, taps, logs = [], [], []
    firewall = False
    ports = []
    for _ in range(3):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            ports.append(sock.getsockname()[1])
    sshbase = ['ssh', '-i', args.ssh_key, '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
               '-o', 'StrictHostKeyChecking=accept-new', '-o', f'UserKnownHostsFile={root}/known_hosts']

    def ssh(i, command, timeout=120):
        return run(*sshbase, '-p', str(ports[i]), 'root@127.0.0.1', command, timeout=timeout)

    def copy(i, source, destination):
        return run('scp', '-i', args.ssh_key, '-o', 'BatchMode=yes',
                   '-o', 'StrictHostKeyChecking=accept-new', '-o', f'UserKnownHostsFile={root}/known_hosts',
                   '-P', str(ports[i]), str(source), 'root@127.0.0.1:' + destination, timeout=60)

    def retry(action, seconds=90):
        deadline = time.monotonic() + seconds
        while True:
            try:
                return action()
            except (RuntimeError, subprocess.TimeoutExpired):
                if time.monotonic() > deadline:
                    raise
                time.sleep(1)

    try:
        run('ip', 'link', 'add', bridge, 'type', 'bridge')
        run('ip', 'link', 'set', bridge, 'up')
        # Restrict the exception to traffic within this disposable bridge;
        # do not change global forwarding policy or existing Docker rules.
        run('iptables', '-I', 'FORWARD', '1', '-i', bridge, '-o', bridge, '-j', 'ACCEPT')
        firewall = True
        for i in range(3):
            tap = bridge + str(i)
            run('ip', 'tuntap', 'add', tap, 'mode', 'tap')
            taps.append(tap)
            run('ip', 'link', 'set', tap, 'master', bridge)
            run('ip', 'link', 'set', tap, 'up')
            overlay = root / f'{i}.qcow2'
            run('qemu-img', 'create', '-f', 'qcow2', '-F', 'qcow2', '-b', str(Path(args.image).resolve()), str(overlay))
            log = open(root / f'guest-{i}.log', 'wb')
            logs.append(log)
            processes.append(subprocess.Popen([
                'qemu-system-x86_64', '-enable-kvm', '-m', '768', '-smp', '2', '-nographic',
                '-drive', f'file={overlay},if=virtio,format=qcow2',
                '-netdev', f'user,id=wan,hostfwd=tcp:127.0.0.1:{ports[i]}-:22',
                '-device', 'virtio-net-pci,netdev=wan,mac=52:54:00:12:34:56',
                '-netdev', f'tap,id=lan,ifname={tap},script=no,downscript=no',
                '-device', f'virtio-net-pci,netdev=lan,mac=52:54:00:81:00:{i+1:02x}'],
                stdout=log, stderr=log))
        def prepare(i):
            retry(lambda: ssh(i, 'true'), 180)
            data = json.loads(ssh(i, 'ip -j link'))
            interface = next(item['ifname'] for item in data if item.get('address') == f'52:54:00:81:00:{i+1:02x}')
            ssh(i, f'ip addr add 192.0.2.{11+i}/24 dev {interface}; ip link set {interface} up')
            if not args.etcd_bin_dir:
                ssh(i, 'DEBIAN_FRONTEND=noninteractive apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y etcd-server etcd-client', 300)
            ssh(i, 'systemctl stop etcd 2>/dev/null || true; mkdir -p /opt/execsnap-ha/bin /opt/execsnap-ha/tls')
            if args.etcd_bin_dir:
                for binary in ('etcd', 'etcdctl'):
                    copy(i, Path(args.etcd_bin_dir)/binary, '/opt/execsnap-ha/bin/' + binary)
                ssh(i, 'chmod 700 /opt/execsnap-ha/bin/*')
            return interface
        with ThreadPoolExecutor(max_workers=3) as pool:
            interfaces = list(pool.map(prepare, range(3)))
        print('Three guests ready', flush=True)
        tls = root / 'tls'
        tls.mkdir()
        run('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2',
            '-subj', '/CN=ExecSnap disposable test CA', '-keyout', str(tls/'ca.key'), '-out', str(tls/'ca.pem'))
        # etcd's JSON gateway rejects authenticated requests presenting a CN:
        # transport identity and token authorization must remain distinct.
        run('openssl', 'req', '-newkey', 'rsa:2048', '-nodes', '-subj', '/O=ExecSnap-test-client',
            '-keyout', str(tls/'client.key'), '-out', str(tls/'client.csr'))
        (tls/'client.ext').write_text('extendedKeyUsage=clientAuth\n')
        run('openssl', 'x509', '-req', '-in', str(tls/'client.csr'), '-CA', str(tls/'ca.pem'),
            '-CAkey', str(tls/'ca.key'), '-CAcreateserial', '-days', '2',
            '-extfile', str(tls/'client.ext'), '-out', str(tls/'client.pem'))
        for i in range(3):
            run('openssl', 'req', '-newkey', 'rsa:2048', '-nodes', '-subj', f'/CN=node{i}',
                '-keyout', str(tls/f'{i}.key'), '-out', str(tls/f'{i}.csr'))
            ext = tls / f'{i}.ext'
            ext.write_text(f'subjectAltName=IP:127.0.0.1,IP:192.0.2.{11+i}\nextendedKeyUsage=serverAuth,clientAuth\n')
            run('openssl', 'x509', '-req', '-in', str(tls/f'{i}.csr'), '-CA', str(tls/'ca.pem'),
                '-CAkey', str(tls/'ca.key'), '-CAcreateserial', '-days', '2', '-extfile', str(ext), '-out', str(tls/f'{i}.pem'))
            for source, name in [(tls/'ca.pem','ca.pem'),(tls/f'{i}.key','node.key'),(tls/f'{i}.pem','node.pem'),
                                 (tls/'client.key','client.key'),(tls/'client.pem','client.pem')]:
                copy(i, source, '/opt/execsnap-ha/tls/' + name)
            for source in Path(__file__).resolve().parents[1].glob('*.py'):
                copy(i, source, '/opt/execsnap-ha/' + source.name)
        cluster = ','.join(f'n{i}=https://192.0.2.{11+i}:2380' for i in range(3))
        for i in range(3):
            p = '/opt/execsnap-ha/tls/'
            binary = '/opt/execsnap-ha/bin/etcd' if args.etcd_bin_dir else 'etcd'
            command = ['systemd-run', '--unit=execsnap-ha-etcd', binary, '--name', f'n{i}',
                '--data-dir', '/opt/execsnap-ha/data', '--initial-cluster', cluster,
                '--listen-client-urls', 'https://0.0.0.0:2379', '--advertise-client-urls', f'https://192.0.2.{11+i}:2379',
                '--listen-peer-urls', f'https://192.0.2.{11+i}:2380', '--initial-advertise-peer-urls', f'https://192.0.2.{11+i}:2380',
                '--cert-file', p+'node.pem', '--key-file', p+'node.key', '--trusted-ca-file', p+'ca.pem', '--client-cert-auth',
                '--peer-cert-file', p+'node.pem', '--peer-key-file', p+'node.key', '--peer-trusted-ca-file', p+'ca.pem', '--peer-client-cert-auth']
            ssh(i, shlex.join(command))
        def ctl(i, operation):
            binary = '/opt/execsnap-ha/bin/etcdctl' if args.etcd_bin_dir else 'etcdctl'
            return ssh(i, 'ETCDCTL_API=3 ' + binary + ' --endpoints=https://127.0.0.1:2379 --cacert=/opt/execsnap-ha/tls/ca.pem --cert=/opt/execsnap-ha/tls/node.pem --key=/opt/execsnap-ha/tls/node.key ' + operation)
        for i in range(3):
            retry(lambda i=i: ctl(i, 'endpoint health'))
        def python(i, code):
            prefix = "from replicated_coordinator import *; s=EtcdStore('https://127.0.0.1:2379','/execsnap/test/state',ca='tls/ca.pem',cert='tls/client.pem',private_key='tls/client.key'); r=ReplicatedCoordinator(s);\n"
            return ssh(i, 'cd /opt/execsnap-ha && python3 -c ' + shlex.quote(prefix + code))
        python(0, "with r.operation(initialize=True): pass")
        python(0, "with r.operation() as c: c.submit({'snapshot':'base','identity':'a'*64,'run':'vm-job'},'vm-key')")
        status = [json.loads(ctl(i, 'endpoint status -w json'))[0]['Status'] for i in range(3)]
        leader = next(i for i, value in enumerate(status) if value['header']['member_id'] == value['leader'])
        survivors = [i for i in range(3) if i != leader]
        # Only disconnect the private replication interface; management SSH
        # remains reachable so rejection on the live isolated leader is tested.
        ssh(leader, f'ip link set {interfaces[leader]} down')
        check = "with r.operation() as c: assert c.list_jobs()[0]['request_key']=='vm-key'"
        retry(lambda: python(survivors[0], check))
        python(leader, "try:\n with r.operation(): pass\nexcept Unavailable: pass\nelse: raise AssertionError('isolated leader accepted operation')")
        ssh(leader, f'ip link set {interfaces[leader]} up')
        retry(lambda: python(leader, check))
        print('PASS: three guest kernels, mutual TLS, leader network partition, minority refusal, rejoin and committed state', flush=True)
        # A paused old member must not prevent the other two progressing.
        ssh(leader, 'systemctl kill --signal=SIGSTOP execsnap-ha-etcd')
        retry(lambda: python(survivors[0], check))
        ssh(leader, 'systemctl kill --signal=SIGCONT execsnap-ha-etcd')
        retry(lambda: python(leader, check))
        print('PASS: suspended member and resumed catch-up', flush=True)
        password = secrets.token_hex(24)
        ctl(0, 'user add root --new-user-password=' + password)
        ctl(0, 'user grant-role root root')
        ctl(0, 'role add execsnap')
        ctl(0, 'role grant-permission execsnap readwrite /execsnap/test/ --prefix=true')
        ctl(0, 'user add execsnap --new-user-password=' + password)
        ctl(0, 'user grant-role execsnap execsnap')
        ctl(0, 'auth enable')
        python(0, "try:\n r.ready()\nexcept Unavailable: pass\nelse: raise AssertionError('unauthenticated access accepted')")
        python(0, "from urllib.request import Request\nimport json\n"
               "request=Request('https://127.0.0.1:2379/v3/auth/authenticate',data=json.dumps({'name':'execsnap','password':" + repr(password) + "}).encode(),headers={'Content-Type':'application/json'})\n"
               "with s.opener.open(request,timeout=5) as response: s.token=json.load(response)['token']\n"
               "with r.operation() as c: assert c.list_jobs()[0]['request_key']=='vm-key'\n"
               "s.token='invalid-token'\ntry:\n r.ready()\nexcept Unavailable: pass\nelse: raise AssertionError('invalid token accepted')")
        print('PASS: etcd role authorization, valid token, unauthenticated and invalid-token rejection', flush=True)
        (root/'result.json').write_text(json.dumps({'passed': True, 'scope': 'three local KVM guests; TLS; partition; suspend; rejoin; auth'}))
    finally:
        for i in range(len(processes)):
            try:
                (root/f'etcd-{i}.log').write_text(ssh(i, 'journalctl -u execsnap-ha-etcd --no-pager', 10))
            except Exception:
                pass
        for process in processes:
            process.kill()
            process.wait(timeout=15)
        for log in logs:
            log.close()
        for tap in taps:
            subprocess.run(['ip','link','del',tap], check=False)
        if firewall:
            subprocess.run(['iptables','-D','FORWARD','-i',bridge,'-o',bridge,'-j','ACCEPT'], check=False)
        subprocess.run(['ip','link','del',bridge], check=False)


if __name__ == '__main__':
    main()
