"""Render Kubernetes JSON manifests without requiring a YAML dependency."""
import json
from pathlib import Path
import re

from kubernetes_controller import GROUP, VERSION, dns_name


def crd(plural, kind, properties, required):
    schema = {'type': 'object', 'required': ['spec'], 'properties': {
        'spec': {'type': 'object', 'required': required, 'properties': properties,
                 'x-kubernetes-validations': [{'rule': 'self == oldSelf', 'message': 'spec is immutable; create a new resource'}]},
        'status': {'type': 'object', 'x-kubernetes-preserve-unknown-fields': True}}}
    return {'apiVersion': 'apiextensions.k8s.io/v1', 'kind': 'CustomResourceDefinition',
            'metadata': {'name': plural + '.' + GROUP},
            'spec': {'group': GROUP, 'scope': 'Namespaced', 'names': {'plural': plural, 'singular': plural[:-1], 'kind': kind},
                     'versions': [{'name': VERSION, 'served': True, 'storage': True, 'schema': {'openAPIV3Schema': schema},
                                   'subresources': {'status': {}}, 'additionalPrinterColumns': [
                                       {'name': 'State', 'type': 'string', 'jsonPath': '.status.state'},
                                       {'name': 'ExternalID', 'type': 'string', 'jsonPath': '.status.externalID'}]}]}}


def definitions():
    native_name = {'type': 'string', 'pattern': '^[A-Za-z0-9_-]{1,128}$'}
    resource_name = {'type': 'string', 'pattern': '^[a-z0-9]([-a-z0-9]*[a-z0-9])?$', 'maxLength': 63}
    timeout = {'type': 'integer', 'minimum': 5, 'maximum': 3600, 'default': 120}
    return [
        crd('execsnapexecutions', 'ExecSnapExecution', {
            'snapshot': native_name, 'identity': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'}, 'node': native_name,
            'labels': {'type': 'object', 'maxProperties': 32, 'additionalProperties': {'type': 'string', 'maxLength': 128}}},
            ['snapshot', 'identity']),
        crd('execsnapcheckpoints', 'ExecSnapCheckpoint', {
            'executions': {'type': 'array', 'minItems': 1, 'maxItems': 32,
                           'items': resource_name, 'x-kubernetes-list-type': 'set'}, 'timeout': timeout}, ['executions']),
        crd('execsnaprecoveries', 'ExecSnapRecovery', {
            'checkpointSet': resource_name, 'mode': {'type': 'string', 'enum': ['branch', 'rollback']}, 'timeout': timeout},
            ['checkpointSet', 'mode'])]


def render(namespace, image, *, storage='10Gi', storage_class=None):
    dns_name(namespace)
    if (not isinstance(image, str) or not image or any(c.isspace() for c in image)
            or (':' not in image.rsplit('/', 1)[-1] and '@sha256:' not in image) or image.endswith(':latest')):
        raise ValueError('supply an explicit image version tag or digest, not latest')
    if not re.fullmatch('[1-9][0-9]*(?:Mi|Gi|Ti)', storage):
        raise ValueError('storage must be a positive Mi, Gi or Ti quantity')
    if storage_class is not None:
        dns_name(storage_class)
    objects = [{'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {'name': namespace}}, *definitions()]

    def resource(api, kind, name, **fields):
        value = {'apiVersion': api, 'kind': kind, 'metadata': {'name': name, 'namespace': namespace}, **fields}
        objects.append(value)
        return value

    resource('v1', 'ServiceAccount', 'execsnap-controller')
    resource('rbac.authorization.k8s.io/v1', 'Role', 'execsnap-controller', rules=[
        {'apiGroups': [GROUP], 'resources': ['execsnapexecutions', 'execsnapcheckpoints', 'execsnaprecoveries'],
         'verbs': ['get', 'list', 'patch']},
        {'apiGroups': [GROUP], 'resources': ['execsnapexecutions/status', 'execsnapcheckpoints/status', 'execsnaprecoveries/status'],
         'verbs': ['get', 'patch']}])
    resource('rbac.authorization.k8s.io/v1', 'RoleBinding', 'execsnap-controller',
             roleRef={'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'Role', 'name': 'execsnap-controller'},
             subjects=[{'kind': 'ServiceAccount', 'name': 'execsnap-controller', 'namespace': namespace}])
    resource('v1', 'Service', 'execsnap-coordinator', spec={
        'selector': {'app.kubernetes.io/name': 'execsnap-coordinator'},
        'ports': [{'name': 'https', 'port': 8790, 'targetPort': 8790}]})

    security = {'runAsNonRoot': True, 'runAsUser': 10001, 'runAsGroup': 10001, 'fsGroup': 10001,
                'seccompProfile': {'type': 'RuntimeDefault'}}
    container_security = {'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True, 'capabilities': {'drop': ['ALL']}}
    init = {'name': 'credentials', 'image': image, 'imagePullPolicy': 'IfNotPresent', 'securityContext': container_security,
            'command': ['python3', '-c', "import shutil,os; shutil.copyfile('/secret/admin.token','/credentials/admin.token'); os.chmod('/credentials/admin.token',0o600)"],
            'volumeMounts': [{'name': 'admin', 'mountPath': '/secret', 'readOnly': True},
                             {'name': 'credentials', 'mountPath': '/credentials'}],
            'resources': {'requests': {'cpu': '10m', 'memory': '32Mi'}, 'limits': {'memory': '128Mi'}}}
    shared_volumes = [{'name': 'admin', 'secret': {'secretName': 'execsnap-admin', 'defaultMode': 0o440,
                                                 'items': [{'key': 'admin.token', 'path': 'admin.token'}]}},
                      {'name': 'credentials', 'emptyDir': {'medium': 'Memory'}}, {'name': 'tmp', 'emptyDir': {}}]
    mounts = [{'name': 'credentials', 'mountPath': '/credentials', 'readOnly': True}, {'name': 'tmp', 'mountPath': '/tmp'}]
    tls_volume = {'name': 'tls', 'secret': {'secretName': 'execsnap-tls', 'defaultMode': 0o440,
                                          'items': [{'key': 'tls.crt', 'path': 'tls.crt'}, {'key': 'tls.key', 'path': 'tls.key'}]}}
    coordinator = {'name': 'coordinator', 'image': image, 'imagePullPolicy': 'IfNotPresent',
                   'securityContext': container_security,
                   'command': ['python3', '/opt/execsnap/coordinator_api.py', '--database', '/state/control.db',
                               '--token-file', '/credentials/admin.token', '--host', '0.0.0.0', '--port', '8790',
                               '--tls-cert', '/tls/tls.crt', '--tls-key', '/tls/tls.key'],
                   'ports': [{'name': 'https', 'containerPort': 8790}],
                   'volumeMounts': [*mounts, {'name': 'tls', 'mountPath': '/tls', 'readOnly': True}, {'name': 'state', 'mountPath': '/state'}],
                   'readinessProbe': {'httpGet': {'path': '/healthz', 'port': 'https', 'scheme': 'HTTPS'}, 'periodSeconds': 3},
                   'resources': {'requests': {'cpu': '100m', 'memory': '128Mi'}, 'limits': {'memory': '512Mi'}}}
    claim = {'accessModes': ['ReadWriteOnce'], 'resources': {'requests': {'storage': storage}}}
    if storage_class is not None:
        claim['storageClassName'] = storage_class
    resource('apps/v1', 'StatefulSet', 'execsnap-coordinator', spec={
        'replicas': 1, 'serviceName': 'execsnap-coordinator', 'updateStrategy': {'type': 'OnDelete'},
        'selector': {'matchLabels': {'app.kubernetes.io/name': 'execsnap-coordinator'}},
        'template': {'metadata': {'labels': {'app.kubernetes.io/name': 'execsnap-coordinator'}}, 'spec': {
            'automountServiceAccountToken': False, 'terminationGracePeriodSeconds': 30, 'securityContext': security,
            'initContainers': [init], 'containers': [coordinator], 'volumes': [*shared_volumes, tls_volume]}},
        'volumeClaimTemplates': [{'metadata': {'name': 'state'}, 'spec': claim}]})
    ca = {'name': 'ca', 'secret': {'secretName': 'execsnap-tls', 'defaultMode': 0o440,
                                  'items': [{'key': 'ca.crt', 'path': 'ca.crt'}]}}
    controller = {'name': 'controller', 'image': image, 'imagePullPolicy': 'IfNotPresent', 'securityContext': container_security,
                  'command': ['python3', '/opt/execsnap/kubernetes_controller.py', '--coordinator',
                              f'https://execsnap-coordinator.{namespace}.svc:8790', '--token-file', '/credentials/admin.token',
                              '--ca-file', '/ca/ca.crt'],
                  'env': [{'name': 'POD_NAMESPACE', 'valueFrom': {'fieldRef': {'fieldPath': 'metadata.namespace'}}}],
                  'volumeMounts': [*mounts, {'name': 'ca', 'mountPath': '/ca', 'readOnly': True}],
                  'readinessProbe': {'exec': {'command': ['python3', '-c',
                      "import pathlib,time; assert time.time()-pathlib.Path('/tmp/execsnap-controller-ready').stat().st_mtime<30"]},
                                     'periodSeconds': 5},
                  'resources': {'requests': {'cpu': '50m', 'memory': '64Mi'}, 'limits': {'memory': '256Mi'}}}
    resource('apps/v1', 'Deployment', 'execsnap-controller', spec={
        'replicas': 1, 'strategy': {'type': 'Recreate'}, 'selector': {'matchLabels': {'app.kubernetes.io/name': 'execsnap-controller'}},
        'template': {'metadata': {'labels': {'app.kubernetes.io/name': 'execsnap-controller'}}, 'spec': {
            'serviceAccountName': 'execsnap-controller', 'securityContext': security,
            'terminationGracePeriodSeconds': 30, 'initContainers': [init], 'containers': [controller],
            'volumes': [*shared_volumes, ca]}}})
    return {'apiVersion': 'v1', 'kind': 'List', 'items': objects}


def register(sub):
    parser = sub.add_parser('kubernetes-render', help='render CRDs and a single-coordinator Kubernetes deployment')
    parser.add_argument('--namespace', default='execsnap')
    parser.add_argument('--image', required=True)
    parser.add_argument('--storage', default='10Gi')
    parser.add_argument('--storage-class')
    parser.add_argument('--output', type=Path)
    def execute(args):
        value = render(args.namespace, args.image, storage=args.storage, storage_class=args.storage_class)
        text = json.dumps(value, indent=2) + '\n'
        if args.output:
            with args.output.open('x', encoding='utf-8') as output:
                output.write(text)
        else:
            print(text, end='')
    parser.set_defaults(fn=execute)
