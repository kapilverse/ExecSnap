"""Namespaced Kubernetes reconciliation for the existing ExecSnap coordinator.

Native execution remains on pre-provisioned Linux agents, not inside these Pods.
"""
import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import signal
import ssl
import threading
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPSHandler

from coordinator_api import APIError, Client, NoRedirect
from execsnap_service import load_token

GROUP = 'execsnap.io'
VERSION = 'v1alpha1'
FINALIZER = GROUP + '/execution-cleanup'
RESOURCES = {'execsnapexecutions': 'jobs', 'execsnapcheckpoints': 'checkpoints', 'execsnaprecoveries': 'recoveries'}
TERMINAL = {'completed', 'failed', 'cancelled'}


class KubernetesAPIError(APIError):
    pass


def dns_name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', value) or len(value) > 63:
        raise ValueError('use a DNS label of at most 63 characters')
    return value


def request_key(obj):
    uid = obj['metadata']['uid']
    if not isinstance(uid, str) or not uid:
        raise ValueError('Kubernetes-assigned resource UID is required')
    return 'k8s-' + hashlib.sha256(uid.encode()).hexdigest()[:40]


def spec_hash(spec):
    value = dict(spec)
    if isinstance(value.get('executions'), list):
        value['executions'] = sorted(value['executions'])  # Kubernetes declares this field a set.
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


class KubernetesClient:
    def __init__(self, origin, token_file, ca_file, *, timeout=5):
        parts = urlsplit(origin)
        if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password
                or parts.path not in ('', '/') or parts.query or parts.fragment):
            raise ValueError('Kubernetes API must be an HTTPS origin')
        self.origin, self.token_file, self.timeout = origin.rstrip('/'), Path(token_file), timeout
        self.opener = build_opener(NoRedirect(), HTTPSHandler(context=ssl.create_default_context(cafile=ca_file)))

    @classmethod
    def in_cluster(cls):
        directory = Path('/var/run/secrets/kubernetes.io/serviceaccount')
        host = os.environ['KUBERNETES_SERVICE_HOST']
        if ':' in host:
            host = '[' + host + ']'
        return cls('https://' + host + ':' + os.environ.get('KUBERNETES_SERVICE_PORT_HTTPS', '443'),
                   directory / 'token', directory / 'ca.crt')

    def request(self, method, path, body=None):
        # Read the projected service-account token for each call so rotation works.
        token = self.token_file.read_text().strip()
        payload = json.dumps(body, allow_nan=False).encode() if body is not None else None
        request = Request(self.origin + path, data=payload, method=method,
                          headers={'Authorization': 'Bearer ' + token,
                                   'Content-Type': 'application/json-patch+json' if method == 'PATCH' else 'application/json'})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                data = response.read(4 * 1024 * 1024 + 1)
                if len(data) > 4 * 1024 * 1024:
                    raise RuntimeError('Kubernetes response exceeds size limit')
                return json.loads(data)
        except HTTPError as exc:
            exc.close()
            raise KubernetesAPIError(exc.code, f'Kubernetes API returned {exc.code}') from exc


class Controller:
    def __init__(self, kubernetes, coordinator, namespace):
        self.kube, self.coordinator, self.namespace = kubernetes, coordinator, dns_name(namespace)

    def path(self, resource, object_name=None):
        if resource not in RESOURCES:
            raise ValueError('unsupported Kubernetes resource')
        path = f'/apis/{GROUP}/{VERSION}/namespaces/{self.namespace}/{resource}'
        return path + '/' + quote(object_name, safe='') if object_name else path

    def patch(self, resource, obj, operations, *, status=False):
        meta = obj['metadata']
        checks = [{'op': 'test', 'path': '/metadata/uid', 'value': meta['uid']},
                  {'op': 'test', 'path': '/metadata/resourceVersion', 'value': meta['resourceVersion']}]
        return self.kube.request('PATCH', self.path(resource, meta['name']) + ('/status' if status else ''), checks + operations)

    def status(self, resource, obj, value):
        if value != obj.get('status', {}):
            return self.patch(resource, obj, [{'op': 'add', 'path': '/status', 'value': value}], status=True)
        return obj

    def reference(self, resource, object_name, cluster):
        dns_name(object_name)
        try:
            obj = self.kube.request('GET', self.path(resource, object_name))
        except KubernetesAPIError as exc:
            if exc.status == 404:
                raise ValueError('referenced Kubernetes resource is not available') from exc
            raise
        status = obj.get('status', {})
        if (obj['metadata'].get('deletionTimestamp') or status.get('clusterID') != cluster
                or not status.get('externalID')):
            raise ValueError('referenced resource is not ready on this coordinator')
        return obj

    def intent(self, resource, obj, cluster):
        spec, key = obj['spec'], request_key(obj)
        if resource == 'execsnapexecutions':
            request = {'snapshot': spec['snapshot'], 'identity': spec['identity'], 'run': key,
                       'labels': spec.get('labels', {})}
            if spec.get('node'):
                request['node'] = spec['node']
            return {'request': request, 'key': key}
        if resource == 'execsnapcheckpoints':
            references = [self.reference('execsnapexecutions', item, cluster) for item in spec['executions']]
            if any(item['status'].get('state') != 'running' for item in references):
                raise ValueError('checkpoint executions must be running')
            return {'name': key, 'jobs': [item['status']['externalID'] for item in references], 'key': key,
                    'timeout': spec.get('timeout', 120)}
        checkpoint = self.reference('execsnapcheckpoints', spec['checkpointSet'], cluster)
        status = checkpoint['status']
        if status.get('state') != 'committed' or not status.get('released'):
            raise ValueError('recovery requires a committed and fully released checkpoint set')
        return {'checkpoint': status['externalID'], 'name': key, 'mode': spec['mode'], 'key': key,
                'timeout': spec.get('timeout', 120)}

    def lookup(self, resource, obj):
        return self.coordinator.request('GET', '/v1/requests/' + RESOURCES[resource] + '/' + request_key(obj))['resource']

    def cleanup(self, resource, obj, external):
        if external is None:
            return True  # Read-only lookup never creates an operation during deletion.
        kind, external_id = RESOURCES[resource], external['id']
        if kind == 'jobs':
            if external['state'] in TERMINAL:
                return True
            self.coordinator.request('POST', '/v1/jobs/' + external_id + '/cancel', {})
        elif kind == 'checkpoints':
            if external['state'] in ('committed', 'aborted'):
                return bool(external['released'])  # Committed artifacts/pins are retained.
            self.coordinator.request('POST', '/v1/checkpoints/' + external_id + '/abort', {})
        else:
            if external['state'] in ('aborted', 'failed', 'completed'):
                return all(member['state'] in TERMINAL for member in external['members'])
            self.coordinator.request('POST', '/v1/recoveries/' + external_id + '/abort', {})
        return False

    def reconcile(self, resource, obj):
        meta, status = obj['metadata'], dict(obj.get('status', {}))
        finalizers = meta.get('finalizers', [])
        deleting = bool(meta.get('deletionTimestamp'))
        if FINALIZER not in finalizers:
            if not deleting:
                self.patch(resource, obj, [{'op': 'add', 'path': '/metadata/finalizers', 'value': [*finalizers, FINALIZER]}])
            return
        cluster = self.coordinator.request('GET', '/v1/nodes')['cluster']
        if status.get('clusterID') not in (None, cluster):
            raise ValueError('coordinator identity changed; retain finalizer and reconcile ownership manually')
        if 'clusterID' not in status:
            # Persist the coordinator binding before the first external mutation.
            self.status(resource, obj, dict(status, clusterID=cluster, specHash=spec_hash(obj['spec']), phase='Pending'))
            return
        if not deleting and status.get('specHash') != spec_hash(obj['spec']):
            raise ValueError('operation spec is immutable; create a new Kubernetes resource')
        external = self.lookup(resource, obj)
        if deleting:
            if self.cleanup(resource, obj, external):
                self.patch(resource, obj, [{'op': 'add', 'path': '/metadata/finalizers',
                                            'value': [item for item in finalizers if item != FINALIZER]}])
            else:
                self.status(resource, obj, dict(status, phase='Deleting', state=external['state'],
                                                externalID=external['id'], error=None))
            return
        if 'intent' not in status:
            # Referenced IDs are pinned once; name reuse cannot retarget a request.
            self.status(resource, obj, dict(status, intent=self.intent(resource, obj, cluster), phase='Pending', error=None))
            return
        # Always retry the exact persisted request. A lost response or restart can
        # never submit a new generation or adopt a changed payload under the key.
        result = self.coordinator.request('POST', '/v1/' + RESOURCES[resource], status['intent'])
        value = dict(status, externalID=result['id'], state=result['state'], observedGeneration=meta.get('generation', 1),
                     phase=result['state'].capitalize(), error=result.get('error'))
        if resource == 'execsnapcheckpoints':
            value.update(released=result['released'], manifestHash=result['manifest_hash'])
        elif resource == 'execsnaprecoveries':
            value.update(decision=result['decision'], manifestHash=result['manifest_hash'], members=result['members'])
        self.status(resource, obj, value)

    def run_once(self):
        for resource in RESOURCES:
            continuation = ''
            while True:
                query = urlencode({'limit': 100, **({'continue': continuation} if continuation else {})})
                page = self.kube.request('GET', self.path(resource) + '?' + query)
                for obj in page['items']:
                    try:
                        self.reconcile(resource, obj)
                    except (OSError, ValueError, RuntimeError) as exc:
                        if isinstance(exc, KubernetesAPIError) and exc.status in (404, 409, 422):
                            continue  # Deleted/replaced objects or optimistic concurrency; retry fresh.
                        logging.warning('reconcile %s/%s failed: %s', resource, obj['metadata']['name'], exc)
                        try:
                            self.status(resource, obj, dict(obj.get('status', {}), phase='Error', error=str(exc)[:512]))
                        except (OSError, ValueError, RuntimeError):
                            pass
                continuation = page.get('metadata', {}).get('continue', '')
                if not continuation:
                    break


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--namespace', default=os.environ.get('POD_NAMESPACE'))
    parser.add_argument('--coordinator', required=True)
    parser.add_argument('--token-file', type=Path, required=True)
    parser.add_argument('--ca-file', type=Path)
    parser.add_argument('--interval', type=float, default=2)
    args = parser.parse_args()
    if not args.namespace or not .2 <= args.interval <= 30:
        parser.error('supply a namespace and an interval between 0.2 and 30 seconds')
    controller = Controller(KubernetesClient.in_cluster(), Client(args.coordinator, load_token(args.token_file), ca_file=args.ca_file), args.namespace)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while not stop.is_set():
        try:
            controller.run_once()
            Path('/tmp/execsnap-controller-ready').touch()
        except (OSError, ValueError, RuntimeError):
            logging.exception('Kubernetes reconciliation loop failed')
        stop.wait(args.interval)


if __name__ == '__main__':
    main()
