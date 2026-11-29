"""Live Kubernetes API/controller acceptance with simulated or native Linux agents.

Uses a dedicated kind-execsnap-* context. Native mode requires root and CRIU.
Neither mode checkpoints Kubernetes Pods; native agents run on the host.
Build/load the project image into the disposable kind cluster before running.
"""
import argparse
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(PROJECT))
from cluster_cli import create_token
from coordinator_api import APIError, Client
from kubernetes_manifests import render
from coordination import snapshot_identity


def wait_for(action, predicate=bool, timeout=90):
    deadline=time.monotonic()+timeout
    last=None
    while time.monotonic()<deadline:
        try:
            last=action()
            if predicate(last):
                return last
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
            pass
        time.sleep(.3)
    raise RuntimeError('acceptance timed out; last status: '+repr(last))


class SimulatedAgent:
    """Control-protocol peer only; intentionally owns no native process."""
    def __init__(self,node,client):
        self.node,self.client=node,client
        self.reports,self.checkpoints=[],[]
        self.catalog={'base':'a'*64}
        self.stop=threading.Event()
        self.hold_stop=False
        self.thread=threading.Thread(target=self.run,daemon=True)
        self.thread.start()

    def run(self):
        while not self.stop.is_set():
            try:
                response=self.client.request('POST',f'/v1/nodes/{self.node}/heartbeat',
                    dict(session=self.node,boot=self.node,catalog=self.catalog,reports=self.reports,
                         checkpoint_reports=self.checkpoints,capabilities=['paused-group-restore-v1']))
                reports=[]
                for job in response['jobs']:
                    if job['stop_requested']:
                        state='running' if self.hold_stop else 'failed'
                    elif job['request'].get('recovery'):
                        state='running' if job['id'] in response['release_jobs'] else 'prepared'
                    else:
                        state='running'
                    reports.append(dict(id=job['id'],fence=job['fence'],state=state))
                self.reports=reports
                self.checkpoints=[]
                for command in response['checkpoints']:
                    value={key:command[key] for key in ('checkpoint','job','fence')}
                    value['state']={'freeze':'frozen','capture':'prepared','release':'released'}[command['action']]
                    if value['state']=='prepared':
                        value['artifact']=dict(snapshot=command['snapshot'],object='c'*64,files_object='v2-'+'d'*64,identity='e'*64)
                        self.catalog[command['snapshot']]='e'*64
                    self.checkpoints.append(value)
            except (OSError,ValueError,RuntimeError):
                pass
            self.stop.wait(.25)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--context',required=True)
    parser.add_argument('--image',default='execsnap:phase10')
    parser.add_argument('--native',action='store_true')
    args=parser.parse_args()
    if not args.context.startswith('kind-execsnap-') or sys.platform!='linux':
        parser.error('run on Linux against a dedicated kind-execsnap-* context')
    if args.native and os.geteuid()!=0:
        parser.error('native acceptance requires root')
    root=Path(tempfile.mkdtemp(prefix='execsnap-kubernetes-'))
    namespace='execsnap-test-'+secrets.token_hex(3)
    print(f'Diagnostics: {root}; namespace: {namespace}; '+('native host agents' if args.native else 'simulated nodes, no native CRIU'),flush=True)
    base=['kubectl','--context',args.context]
    def kube(*arguments,input=None,check=True):
        result=subprocess.run([*base,*arguments],input=json.dumps(input) if input is not None else None,
                              text=True,capture_output=True,timeout=200)
        if check and result.returncode:
            raise RuntimeError('kubectl failed: '+result.stderr)
        return result
    def apply(value):
        kube('apply','-f','-',input=value)
    def get(resource,label):
        result=kube('-n',namespace,'get',resource,label,'-o','json',check=False)
        if result.returncode:
            if 'NotFound' in result.stderr:
                return None
            raise RuntimeError(result.stderr)
        return json.loads(result.stdout)
    def create(kind,label,spec):
        apply(dict(apiVersion='execsnap.io/v1alpha1',kind=kind,metadata=dict(name=label,namespace=namespace),spec=spec))
    def state(resource,label,target):
        return wait_for(lambda:get(resource,label),lambda obj:bool(obj) and obj.get('status',{}).get('state')==target)
    def delete(resource,label):
        kube('-n',namespace,'delete',resource,label,'--wait=false')
    def deleted(resource,label):
        wait_for(lambda:get(resource,label),lambda obj:obj is None)

    agents=[]
    native_agents=[]
    native_logs=[]
    source=None
    forward=None
    log=None
    try:
        kube('create','namespace',namespace)
        create_token(root/'admin.token')
        subprocess.run(['openssl','req','-x509','-nodes','-newkey','rsa:2048','-days','1','-subj','/CN=execsnap-test-ca',
                        '-keyout',str(root/'ca.key'),'-out',str(root/'ca.crt')],check=True,capture_output=True)
        subprocess.run(['openssl','req','-new','-nodes','-newkey','rsa:2048','-subj','/CN=execsnap-coordinator',
                        '-keyout',str(root/'tls.key'),'-out',str(root/'server.csr')],check=True,capture_output=True)
        (root/'extensions').write_text(f'subjectAltName=DNS:execsnap-coordinator.{namespace}.svc,DNS:localhost,IP:127.0.0.1\nextendedKeyUsage=serverAuth\n')
        subprocess.run(['openssl','x509','-req','-in',str(root/'server.csr'),'-CA',str(root/'ca.crt'),'-CAkey',str(root/'ca.key'),
                        '-CAcreateserial','-out',str(root/'tls.crt'),'-days','1','-extfile',str(root/'extensions')],check=True,capture_output=True)
        kube('-n',namespace,'create','secret','generic','execsnap-admin','--from-file=admin.token='+str(root/'admin.token'))
        kube('-n',namespace,'create','secret','generic','execsnap-tls',
             '--from-file=tls.crt='+str(root/'tls.crt'),'--from-file=tls.key='+str(root/'tls.key'),'--from-file=ca.crt='+str(root/'ca.crt'))
        manifest=render(namespace,args.image,storage='1Gi')
        (root/'manifests.json').write_text(json.dumps(manifest,indent=2))
        apply(manifest)
        for definition in [i for i in manifest['items'] if i['kind']=='CustomResourceDefinition']:
            kube('wait','--for=condition=Established','crd/'+definition['metadata']['name'],'--timeout=90s')
        wait_for(lambda:get('pod','execsnap-coordinator-0'))
        kube('-n',namespace,'wait','--for=condition=Ready','pod/execsnap-coordinator-0','--timeout=180s')
        kube('-n',namespace,'rollout','status','deployment/execsnap-controller','--timeout=180s')
        with socket.socket() as listener:
            listener.bind(('127.0.0.1',0))
            port=listener.getsockname()[1]
        log=(root/'port-forward.log').open('ab')
        forward=subprocess.Popen([*base,'-n',namespace,'port-forward','service/execsnap-coordinator',f'{port}:8790'],stdout=log,stderr=log)
        url=f'https://127.0.0.1:{port}'
        client=Client(url,(root/'admin.token').read_text().strip(),ca_file=root/'ca.crt')
        cluster=wait_for(lambda:client.request('GET','/v1/nodes'))['cluster']
        with socket.create_connection(('127.0.0.1',port),timeout=3):
            # An accepted TCP connection that sends no TLS handshake must not
            # monopolize the coordinator's accept loop or prevent heartbeats.
            client.request('GET','/v1/nodes')
        try:
            Client(url,(root/'admin.token').read_text().strip()).request('GET','/v1/nodes')
        except OSError:
            pass  # The disposable CA was not installed in the system trust store.
        else:
            raise RuntimeError('TLS accepted an untrusted coordinator certificate')
        try:
            Client(url,'invalid-token',ca_file=root/'ca.crt').request('GET','/v1/nodes')
        except APIError as exc:
            assert exc.status==401
        else:
            raise RuntimeError('coordinator accepted an invalid bearer token')
        identity='a'*64
        if args.native:
            data=root/'data'
            data.mkdir()
            worker="""import json,secrets,sys,time
from pathlib import Path
root=Path(sys.argv[1]); token=secrets.token_hex(16)
for counter in range(6000):
    held=(root/'hold').exists()
    pending=root/'state.tmp'
    pending.write_text(json.dumps(dict(token=token,counter=counter,held=held)))
    pending.replace(root/'state.json')
    time.sleep(1 if held else .1)
"""
            source=subprocess.Popen([sys.executable,'-c',worker,str(data)],cwd='/',stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
            before=wait_for(lambda:json.loads((data/'state.json').read_text()))
            os.kill(source.pid,signal.SIGSTOP)
            def cli(store,*arguments):
                subprocess.run([sys.executable,str(PROJECT/'execsnap.py'),*arguments],
                               env=dict(os.environ,EXECSNAP_STORE=str(store)),check=True,timeout=90,
                               stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            cli(root/'source','migration-capture',str(source.pid),'base','--files',str(data),'--stop-source')
            cli(root/'source','migration-export','base',str(root/'transfer.bundle'))
            identity=snapshot_identity(json.loads((root/'source/refs/base').read_text()))
        for node in ('a','b'):
            token=secrets.token_urlsafe(48)
            client.request('POST','/v1/nodes',dict(node=node,token=token,capacity=2,labels={}))
            if args.native:
                path=root/(node+'.token')
                path.write_text(token)
                path.chmod(0o600)
                cli(root/node,'migration-import',str(root/'transfer.bundle'))
                agent_log=(root/('agent-'+node+'.log')).open('ab')
                native_logs.append(agent_log)
                native_agents.append(subprocess.Popen([sys.executable,str(PROJECT/'node_agent.py'),'--node',node,
                    '--coordinator',url,'--token-file',str(path),'--store',str(root/node),'--ca-file',str(root/'ca.crt'),
                    '--interval','.5'],stdin=subprocess.DEVNULL,stdout=agent_log,stderr=agent_log))
            else:
                agents.append(SimulatedAgent(node,Client(url,token,ca_file=root/'ca.crt')))
            create('ExecSnapExecution',node,dict(snapshot='base',identity=identity,node=node))
        originals={node:state('execsnapexecutions',node,'running')['status']['externalID'] for node in ('a','b')}
        def runtime(node,run):
            return json.loads((root/node/'runs'/(run+'.json')).read_text())
        def original_run(node):
            return get('execsnapexecutions',node)['status']['intent']['request']['run']
        def workload_state(node,run):
            return json.loads((Path(runtime(node,run)['workspace_path'])/'state.json').read_text())
        if args.native:
            for node in ('a','b'):
                assert workload_state(node,original_run(node))['token']==before['token']
        rejected=kube('-n',namespace,'patch','execsnapexecution','a','--type=merge','-p',json.dumps({'spec':{'node':'b'}}),check=False)
        if rejected.returncode==0 or 'immutable' not in rejected.stderr:
            raise RuntimeError('live schema accepted an immutable spec edit: '+rejected.stderr)
        kube('-n',namespace,'rollout','restart','deployment/execsnap-controller')
        kube('-n',namespace,'rollout','status','deployment/execsnap-controller','--timeout=90s')
        assert len(client.request('GET','/v1/jobs')['jobs'])==2
        assert client.request('GET','/v1/nodes')['cluster']==cluster
        if args.native:
            for node in ('a','b'):
                (Path(runtime(node,original_run(node))['workspace_path'])/'hold').touch()
                wait_for(lambda n=node:workload_state(n,original_run(n)),lambda value:value['held'])
        create('ExecSnapCheckpoint','saved',dict(executions=['a','b'],timeout=60))
        saved=state('execsnapcheckpoints','saved','committed')
        wait_for(lambda:get('execsnapcheckpoints','saved'),lambda obj:obj['status'].get('released'))
        if args.native:
            for node in ('a','b'):
                (Path(runtime(node,original_run(node))['workspace_path'])/'hold').unlink()
                wait_for(lambda n=node:workload_state(n,original_run(n)),lambda value:not value['held'])
        create('ExecSnapRecovery','branch',dict(checkpointSet='saved',mode='branch',timeout=60))
        branched=state('execsnaprecoveries','branch','running')
        assert branched['status']['decision']=='commit'
        if args.native:
            for member in branched['status']['members']:
                node,run=member['node'],member['run']
                assert workload_state(node,run)['token']==before['token']
                assert runtime(node,run)['identity']['pid_ns']!=runtime(node,original_run(node))['identity']['pid_ns']
                (Path(runtime(node,run)['workspace_path'])/'hold').unlink()
                wait_for(lambda:workload_state(node,run),lambda value:not value['held'])
            native_agents[1].send_signal(signal.SIGSTOP)
        else:
            agents[1].hold_stop=True
        delete('execsnaprecoveries','branch')
        wait_for(lambda:get('execsnaprecoveries','branch'),lambda obj:obj['metadata'].get('deletionTimestamp') and obj.get('status',{}).get('phase')=='Deleting')
        time.sleep(2)
        assert get('execsnaprecoveries','branch')['metadata'].get('finalizers')
        if args.native:
            native_agents[1].send_signal(signal.SIGCONT)
        else:
            agents[1].hold_stop=False
        deleted('execsnaprecoveries','branch')
        assert all(j['state']=='running' for j in client.request('GET','/v1/jobs')['jobs'] if j['id'] in originals.values())
        create('ExecSnapRecovery','rollback',dict(checkpointSet='saved',mode='rollback',timeout=60))
        rolled=state('execsnaprecoveries','rollback','running')
        assert rolled['status']['decision']=='commit'
        if args.native:
            for member in rolled['status']['members']:
                assert workload_state(member['node'],member['run'])['token']==before['token']
        assert all(j['state']=='cancelled' for j in client.request('GET','/v1/jobs')['jobs'] if j['id'] in originals.values())
        delete('execsnaprecoveries','rollback')
        deleted('execsnaprecoveries','rollback')
        delete('execsnapcheckpoints','saved')
        deleted('execsnapcheckpoints','saved')
        checkpoint=client.request('GET','/v1/checkpoints/'+saved['status']['externalID'])
        assert checkpoint['state']=='committed' and checkpoint['manifest_hash']==saved['status']['manifestHash']
        for node in ('a','b'):
            delete('execsnapexecutions',node)
            deleted('execsnapexecutions',node)
        (root/'result.json').write_text(json.dumps(dict(passed=True,cluster=cluster,originals=originals,
                                                       native_criu_executed=args.native),indent=2))
        print('PASS live Kubernetes CRDs, TLS, RBAC, controller restart, checkpoint/recovery protocol, immutable specs and deletion finalizers',
              '(native CRIU host agents)' if args.native else '(simulated nodes)',flush=True)
        kube('delete','namespace',namespace,'--wait=false')
    except BaseException:
        (root/'pods.txt').write_text(kube('-n',namespace,'get','pods','-o','wide',check=False).stdout)
        for component in ('execsnap-controller','execsnap-coordinator'):
            result=kube('-n',namespace,'logs','-l','app.kubernetes.io/name='+component,'--all-containers=true','--tail=60',check=False)
            (root/(component+'.log')).write_text(result.stdout+result.stderr)
        print('FAIL: retained namespace and diagnostics for inspection',flush=True)
        raise
    finally:
        for agent in agents:
            agent.stop.set()
            agent.thread.join(timeout=10)
        for agent in native_agents:
            if agent.poll() is None:
                agent.send_signal(signal.SIGCONT)
                agent.terminate()
                try:
                    agent.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    agent.kill()
                    agent.wait(timeout=5)
        if source is not None:
            if source.poll() is None:
                source.kill()
            source.wait(timeout=5)
        for native_log in native_logs:
            native_log.close()
        if forward is not None:
            forward.terminate()
            forward.wait(timeout=10)
        if log is not None:
            log.close()


if __name__=='__main__':
    main()
