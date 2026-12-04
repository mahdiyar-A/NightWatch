import re
from urllib.parse import quote
from ._common import Provider, error, out, spec

KINDS = {
    'pod': ('api/v1', 'pods', True), 'service': ('api/v1', 'services', True),
    'endpoints': ('api/v1', 'endpoints', True), 'node': ('api/v1', 'nodes', False),
    'event': ('api/v1', 'events', True), 'configmap': ('api/v1', 'configmaps', True),
    'deployment': ('apis/apps/v1', 'deployments', True), 'replicaset': ('apis/apps/v1', 'replicasets', True),
    'ingress': ('apis/networking.k8s.io/v1', 'ingresses', True),
    'hpa': ('apis/autoscaling/v2', 'horizontalpodautoscalers', True),
    # storage, batch and certificate state: read-only, secrets are still never readable
    'pvc': ('api/v1', 'persistentvolumeclaims', True), 'job': ('apis/batch/v1', 'jobs', True),
    'certificate': ('apis/cert-manager.io/v1', 'certificates', True),
    'challenge': ('apis/acme.cert-manager.io/v1', 'challenges', True),
}
SECRET = re.compile(r'(secret|password|passwd|token|api[_-]?key|credential|private[_-]?key)', re.I)
SECRET_VALUE = re.compile(r'(?:^Bearer\s+|-----BEGIN .*PRIVATE KEY-----|^AKIA[0-9A-Z]{16}$|^sk-[A-Za-z0-9_-]{16,}|^eyJ[A-Za-z0-9_-]+\.eyJ)', re.I)


def clean(value):
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in ('data', 'binaryData'):
                continue
            if key == 'value' and (SECRET.search(str(value.get('name', ''))) or SECRET_VALUE.search(str(item))):
                result[key] = '[REDACTED]'
            else:
                result[key] = clean(item)
        return result
    return value


class KubernetesProvider(Provider):
    name = 'kubernetes'
    tools = [spec('k8s_get')]

    def __init__(self, api_url, token, ca=None, client=None):
        self.base_url, self.token, self.verify, self.client = api_url.rstrip('/'), token, ca if ca is not None else True, client

    async def execute(self, args):
        kind = str(args.get('kind', '')).lower()
        if kind not in KINDS:
            return error('kind is not permitted', refused=True)
        for field in ('name', 'namespace'):
            if args.get(field) and not re.fullmatch(r'[a-z0-9]([-a-z0-9.]*[a-z0-9])?', str(args[field])):
                return error('invalid Kubernetes name or namespace')
        prefix, resource, namespaced = KINDS[kind]
        path = '/' + prefix
        if namespaced and args.get('namespace'):
            path += '/namespaces/' + quote(str(args['namespace']), safe='')
        path += '/' + resource
        if args.get('name'):
            # Namespaced single-object reads require a namespace.
            if namespaced and not args.get('namespace'):
                return error('namespace required when specifying a name')
            path += '/' + quote(str(args['name']), safe='')
        data = await self.get(self.base_url + path, headers={'Authorization': 'Bearer ' + self.token})
        items = data.get('items', []) if 'items' in data else [data]
        rows = []
        for item in items:
            item = clean(item)
            meta = item.get('metadata', {})
            name = meta.get('name', '')
            rows.append({'id': f'k8s-{kind}-{name}', 'kind': kind, 'name': name, 'namespace': meta.get('namespace'), 'status': item.get('status', {}), 'object': item})
        return out(rows)



