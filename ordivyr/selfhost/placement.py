"""Drawing placement uses existing managed engines and durable tenant capacity.

Only a running managed engine establishes a GPU association. An arbitrary
loopback URL does not establish which GPU, if any, serves its requests.
"""
import hashlib
from pathlib import Path
from urllib.parse import urlparse


def is_local(endpoint):
    return (urlparse(endpoint.get('base', '')).hostname in ('127.0.0.1', 'localhost', '::1')
            and endpoint.get('protocol') != 'cli' and not endpoint.get('paid'))


def binding(endpoint, price=None):
    return {'endpoint': {k: endpoint.get(k) for k in
                         ('id', 'provider', 'base', 'protocol', 'paid', 'authorized', 'caps', 'capabilities', 'models')},
            'price': list(price) if price is not None else None}


def task_tenant(step, default='default'):
    return (step.get('resource') or {}).get('tenant', default)


def task_key(run_id, step, default='default'):
    key = run_id + ':' + step['id']
    tenant = task_tenant(step, default)
    return key if tenant == 'default' else tenant + '\x1f' + key


def _queue(key):
    return 'canvas-resource-' + hashlib.sha256(key.encode()).hexdigest()[:32]


def resource_constraints(resource):
    return {k: resource.get(k) for k in ('kind', 'tenant', 'gpu_uuid', 'model_identity', 'ctx')}


def resources(endpoints, instances=(), gpus=(), allowed_uuids=None):
    """Pure placement snapshot; does not start an engine or change GPU policy."""
    devices = {g['index']: g for g in gpus}
    out = {}
    for ep in endpoints:
        if not is_local(ep): continue
        url = urlparse(ep['base'])
        key = f'{url.scheme}://loopback:{url.port or 80}{url.path.rstrip("/")}'
        resource = {'kind': 'endpoint', 'tenant': _queue(key), 'slots': 1,
                    'gpu_uuid': None, 'gpu_name': None, 'gpu_index': None,
                    'notice': 'GPU association unknown; this local endpoint is serialized.'}
        for instance in instances:
            if instance.get('port') != url.port or url.path.rstrip('/') != '/v1': continue
            if instance.get('state') != 'running':
                resource['unavailable'] = 'Managed model is not running; wait for it or restart it in Model & Agent Hub.'
                break
            try:
                path = Path(instance['model'])
                stat = path.stat()
                model_identity = [str(path.resolve()), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
            except (OSError, KeyError):
                resource['unavailable'] = 'Managed model file is unavailable; restore it in Model & Agent Hub.'
                break
            resource.update(model_identity=model_identity, ctx=instance.get('ctx'))
            gpu_index = instance.get('gpu')
            if gpu_index is None:
                resource.update(kind='cpu', notice='Managed CPU model; one drawing step at a time on this endpoint.')
                break
            gpu = devices.get(gpu_index)
            uuid = instance.get('gpu_uuid')
            if not gpu or not uuid or gpu.get('uuid') != uuid:
                resource['unavailable'] = 'GPU identity changed or disappeared; reconnect the managed model.'
                break
            if allowed_uuids is not None and uuid not in allowed_uuids:
                resource['unavailable'] = 'GPU is reserved by the current device policy; choose another model.'
                break
            resource.update(kind='gpu', tenant=_queue('gpu:' + uuid), gpu_uuid=uuid,
                            gpu_index=gpu_index, gpu_name=gpu['name'], model_identity=model_identity,
                            model_reserved_mb=instance.get('need_mb'), ctx=instance.get('ctx'),
                            notice='Model already loaded; drawing steps share one durable slot on this GPU.')
            break
        out[ep['id']] = resource
    return out
