from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from coordination import Coordinator
from coordinator_api import APIError
from kubernetes_controller import Controller, FINALIZER, KubernetesAPIError, KubernetesClient, request_key
from kubernetes_manifests import definitions, render


class MemoryKubernetes:
    """API-shaped object store enforcing UID/resourceVersion patch preconditions."""
    def __init__(self):
        self.objects = {}

    def request(self, method, path, body=None):
        path = path.split('?')[0]
        base = path.removesuffix('/status')
        if method == 'GET':
            if base in self.objects:
                return deepcopy(self.objects[base])
            return {'items': [deepcopy(value) for key, value in self.objects.items() if key.rsplit('/',1)[0]==base]}
        obj = self.objects[base]
        for operation in body[:2]:
            field = operation['path'].split('/')[-1]
            if obj['metadata'][field] != operation['value']:
                raise KubernetesAPIError(422, 'patch precondition failed')
        for operation in body[2:]:
            if operation['path'] == '/status':
                obj['status'] = deepcopy(operation['value'])
            else:
                obj['metadata']['finalizers'] = operation['value']
        obj['metadata']['resourceVersion'] = str(int(obj['metadata']['resourceVersion'])+1)
        result = deepcopy(obj)
        if obj['metadata'].get('deletionTimestamp') and not obj['metadata'].get('finalizers'):
            del self.objects[base]
        return result


class CoordinatorClient:
    def __init__(self, coordinator):
        self.c = coordinator
        self.lose_response = False

    def request(self, method, path, body=None):
        if path == '/v1/nodes':
            return {'cluster': self.c.cluster_id(), 'nodes': self.c.list_nodes()}
        parts = path.split('/')
        if method == 'GET' and parts[2]=='requests':
            return {'resource': self.c.lookup_request(parts[3],parts[4])}
        if len(parts)==5:
            manager = self.c if parts[2]=='jobs' else getattr(self.c, parts[2])
            getattr(manager, 'cancel' if parts[2]=='jobs' else 'abort')(parts[3])
            return {}
        if parts[2]=='jobs':
            result = self.c.submit(body['request'],body['key'])
        elif parts[2]=='checkpoints':
            result = self.c.checkpoints.create(body['name'],body['jobs'],body['key'],body['timeout'])
        else:
            result = self.c.recoveries.create(body['checkpoint'],body['name'],body['mode'],body['key'],body['timeout'])
        if self.lose_response:
            self.lose_response=False
            raise OSError('lost create response')
        return result


class KubernetesControllerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root, self.now = Path(temp.name), 1000
        self.c = Coordinator(self.root/'cluster.db', clock=lambda:self.now)
        self.kube, self.client = MemoryKubernetes(), CoordinatorClient(self.c)
        self.controller = Controller(self.kube, self.client, 'execsnap')

    def create(self, resource='execsnapexecutions', label='first', spec=None):
        path = self.controller.path(resource,label)
        self.kube.objects[path] = {'metadata': {'name':label,'namespace':'execsnap','uid':'uid-'+label,
                                                'resourceVersion':'1','generation':1},
                                   'spec': spec or {'snapshot':'base','identity':'a'*64}}
        return path

    def step(self, path, count=1):
        for _ in range(count):
            obj = deepcopy(self.kube.objects[path])
            self.controller.reconcile(path.split('/')[-2],obj)
        return deepcopy(self.kube.objects.get(path))

    def delete(self,path):
        self.kube.objects[path]['metadata']['deletionTimestamp']='2026-11-29T00:00:00Z'

    def beat(self,node,**extra):
        catalog={'base':'a'*64}
        for cp in self.c.checkpoints.list():
            catalog.update({m['snapshot']:'e'*64 for m in cp['members'] if m['node']==node})
        return self.c.heartbeat(node,dict(session=node,boot=node,catalog=catalog,reports=[],
                                         capabilities=['paused-group-restore-v1'],**extra))

    def checkpoint(self):
        paths=[]
        for node in ('a','b'):
            self.c.add_node(node,node*48,2,{})
            path=self.create(label=node,spec={'snapshot':'base','identity':'a'*64,'node':node})
            self.step(path,4)
            owned=self.beat(node)['jobs'][0]
            self.c.heartbeat(node,dict(session=node,boot=node,catalog={'base':'a'*64},
                                      capabilities=['paused-group-restore-v1'],
                                      reports=[dict(id=owned['id'],fence=owned['fence'],state='running')]))
            self.step(path)
            paths.append(path)
        path=self.create('execsnapcheckpoints','saved',{'executions':['a','b'],'timeout':30})
        obj=self.step(path,4)
        checkpoint=obj['status']['externalID']
        commands={node:self.beat(node)['checkpoints'][0] for node in ('a','b')}
        for state in ('frozen','prepared','released'):
            for node,cmd in commands.items():
                report={key:cmd[key] for key in ('checkpoint','job','fence')}
                report['state']=state
                if state=='prepared':
                    report['artifact']=dict(snapshot=cmd['snapshot'],object='c'*64,files_object='v2-'+'d'*64,identity='e'*64)
                self.beat(node,checkpoint_reports=[report])
        self.step(path)
        return path,checkpoint

    def test_finalizer_and_durable_intent_precede_external_creation(self):
        path=self.create()
        self.step(path,3)
        self.assertEqual(self.c.list_jobs(),[])
        obj=self.kube.objects[path]
        self.assertIn(FINALIZER,obj['metadata']['finalizers'])
        self.assertIn('intent',obj['status'])
        self.assertEqual(self.step(path)['status']['state'],'queued')

    def test_lost_response_and_restart_never_duplicate_submission(self):
        path=self.create()
        self.step(path,3)
        self.client.lose_response=True
        with self.assertRaises(OSError):
            self.step(path)
        self.c=Coordinator(self.root/'cluster.db',clock=lambda:self.now)
        self.client.c=self.c
        self.controller=Controller(self.kube,self.client,'execsnap')
        obj=self.step(path,3)
        self.assertEqual(len(self.c.list_jobs()),1)
        self.assertEqual(obj['status']['externalID'],self.c.list_jobs()[0]['id'])

    def test_delete_before_create_uses_lookup_without_submitting(self):
        path=self.create()
        self.step(path,3)
        self.delete(path)
        self.step(path)
        self.assertNotIn(path,self.kube.objects)
        self.assertEqual(self.c.list_jobs(),[])

    def test_deletion_after_lost_response_finds_and_cancels_operation(self):
        path=self.create()
        self.step(path,3)
        self.client.lose_response=True
        with self.assertRaises(OSError):
            self.step(path)
        self.delete(path)
        self.step(path,2)
        self.assertNotIn(path,self.kube.objects)
        self.assertEqual(self.c.list_jobs()[0]['state'],'cancelled')

    def test_unknown_ownership_blocks_finalizer_until_confirmed_fence(self):
        self.c.add_node('a','a'*48,1,{})
        path=self.create()
        self.step(path,4)
        job=self.beat('a')['jobs'][0]
        self.now+=21
        self.delete(path)
        self.step(path,3)
        self.assertIn(FINALIZER,self.kube.objects[path]['metadata']['finalizers'])
        self.assertEqual(self.c.list_nodes()[0]['occupied'],1)
        self.c.fence(job['id'],True)
        self.step(path)
        self.assertNotIn(path,self.kube.objects)

    def test_coordinator_identity_change_never_adopts_or_cleans_wrong_cluster(self):
        path=self.create()
        self.step(path,4)
        self.client.c=Coordinator(self.root/'different.db')
        self.delete(path)
        with self.assertRaisesRegex(ValueError,'identity changed'):
            self.step(path)
        self.assertIn(FINALIZER,self.kube.objects[path]['metadata']['finalizers'])
        self.assertEqual(self.c.list_jobs()[0]['state'],'queued')

    def test_uid_version_preconditions_and_unrelated_finalizers_are_preserved(self):
        path=self.create()
        self.kube.objects[path]['metadata']['finalizers']=['other.example/finalizer']
        stale=deepcopy(self.kube.objects[path])
        self.step(path)
        with self.assertRaises(KubernetesAPIError):
            self.controller.reconcile('execsnapexecutions',stale)
        self.step(path,3)
        self.delete(path)
        self.step(path,2)
        self.assertEqual(self.kube.objects[path]['metadata']['finalizers'],['other.example/finalizer'])

    def test_spec_mutation_rejected_but_cleanup_uses_original_intent(self):
        path=self.create()
        self.step(path,4)
        self.kube.objects[path]['spec']['snapshot']='different'
        with self.assertRaisesRegex(ValueError,'immutable'):
            self.step(path)
        self.delete(path)
        self.step(path,2)
        self.assertEqual(self.c.list_jobs()[0]['state'],'cancelled')

    def test_checkpoint_and_recovery_deletion_preserve_committed_manifest(self):
        checkpoint_path,checkpoint=self.checkpoint()
        manifest=self.c.checkpoints.get(checkpoint)['manifest_hash']
        recovery_path=self.create('execsnaprecoveries','branch',{'checkpointSet':'saved','mode':'branch'})
        recovery=self.step(recovery_path,4)['status']
        self.assertEqual(recovery['state'],'preparing')
        self.delete(recovery_path)
        self.step(recovery_path)
        for member in self.c.recoveries.get(recovery['externalID'])['members']:
            self.c.fence(member['job'],True)
        self.step(recovery_path)
        self.assertNotIn(recovery_path,self.kube.objects)
        self.delete(checkpoint_path)
        self.step(checkpoint_path)
        self.assertNotIn(checkpoint_path,self.kube.objects)
        self.assertEqual(self.c.checkpoints.get(checkpoint)['manifest_hash'],manifest)

    def test_reference_ids_are_pinned_before_creation(self):
        _,checkpoint=self.checkpoint()
        path=self.create('execsnaprecoveries','branch',{'checkpointSet':'saved','mode':'branch'})
        self.step(path,3)
        self.kube.objects[self.controller.path('execsnapcheckpoints','saved')]['status']['externalID']='replacement'
        self.step(path)
        self.assertEqual(self.c.recoveries.list()[0]['checkpoint'],checkpoint)

    def test_checkpoint_set_order_does_not_change_immutable_intent(self):
        path,checkpoint=self.checkpoint()
        intent=deepcopy(self.kube.objects[path]['status']['intent'])
        self.kube.objects[path]['spec']['executions'].reverse()
        self.step(path)
        self.assertEqual(self.kube.objects[path]['status']['intent'],intent)
        self.assertEqual(self.kube.objects[path]['status']['externalID'],checkpoint)

    def test_lookup_never_mutates_absent_requests_and_is_kind_scoped(self):
        self.assertIsNone(self.c.lookup_request('jobs','absent'))
        self.assertEqual(self.c.list_jobs(),[])
        with self.assertRaises(ValueError):
            self.c.lookup_request('nodes','absent')


class KubernetesManifestTests(unittest.TestCase):
    def test_crds_enforce_immutable_specs_and_status_subresources(self):
        for crd in definitions():
            version=crd['spec']['versions'][0]
            self.assertIn('status',version['subresources'])
            self.assertEqual(version['schema']['openAPIV3Schema']['properties']['spec']['x-kubernetes-validations'][0]['rule'],'self == oldSelf')

    def test_deployment_has_persistent_single_writer_tls_and_scoped_permissions(self):
        items=render('execsnap','example/execsnap:v10')['items']
        coordinator=next(i for i in items if i['kind']=='StatefulSet')
        self.assertEqual(coordinator['spec']['template']['spec']['containers'][0]['readinessProbe']['httpGet']['path'], '/readyz')
        self.assertEqual(coordinator['spec']['replicas'],1)
        self.assertEqual(coordinator['spec']['volumeClaimTemplates'][0]['spec']['accessModes'],['ReadWriteOnce'])
        self.assertFalse(coordinator['spec']['template']['spec']['automountServiceAccountToken'])
        role=next(i for i in items if i['kind']=='Role')
        self.assertNotIn('secrets',json.dumps(role))
        self.assertNotIn('*',json.dumps(role))
        controller=next(i for i in items if i['kind']=='Deployment')
        ca=next(v for v in controller['spec']['template']['spec']['volumes'] if v['name']=='ca')
        self.assertEqual(ca['secret']['items'],[{'key':'ca.crt','path':'ca.crt'}])
        for workload in (controller,coordinator):
            self.assertTrue(workload['spec']['template']['spec']['securityContext']['runAsNonRoot'])
            command=workload['spec']['template']['spec']['containers'][0]['command']
            self.assertTrue('--tls-cert' in command or '--ca-file' in command)

    def test_render_rejects_unsafe_or_unversioned_options(self):
        for image in ('example/execsnap','example/execsnap:latest','bad image:v1'):
            with self.assertRaises(ValueError):
                render('execsnap',image)
        with self.assertRaises(ValueError):
            render('../escape','execsnap:v1')
        with self.assertRaises(ValueError):
            render('execsnap','execsnap:v1',storage='0Gi')

    def test_kubernetes_client_rejects_plaintext_and_rotates_projected_token(self):
        with self.assertRaises(ValueError):
            KubernetesClient('http://localhost','token',None)
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'token'
            path.write_text('first')
            client=KubernetesClient('https://cluster.example',path,None)
            response=Mock()
            response.__enter__=Mock(return_value=response)
            response.__exit__=Mock(return_value=False)
            response.read.return_value=b'{}'
            client.opener=Mock()
            client.opener.open.return_value=response
            client.request('GET','/api')
            self.assertEqual(client.opener.open.call_args.args[0].get_header('Authorization'),'Bearer first')
            path.write_text('second')
            client.request('GET','/api')
            self.assertEqual(client.opener.open.call_args.args[0].get_header('Authorization'),'Bearer second')
