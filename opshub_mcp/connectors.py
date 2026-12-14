"""Read-only live provider observations. Fixed requests, bounded projections."""
import json
import math
import ssl
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from .live_config import LiveConfig
from .store import StoreError

MAX_BYTES = 1024 * 1024
MAX_SECONDS = 8


def get_json(endpoint, path, params=None):
    # Endpoint and path are derived exclusively from deployment bindings.
    # Network egress controls are still mandatory; DNS is deployment-trusted.
    headers = {'Accept': 'application/json', 'Accept-Encoding': 'identity'}
    if endpoint.token:
        headers['Authorization'] = 'Bearer ' + endpoint.token
    try:
        context = ssl.create_default_context(cafile=endpoint.ca_file or None)
        started = time.monotonic()
        with httpx.Client(verify=context, trust_env=False, follow_redirects=False,
                timeout=httpx.Timeout(3.0), auth=endpoint.auth, headers=headers) as client:
            with client.stream('GET', endpoint.url + path, params=params) as response:
                if response.status_code != 200:
                    raise StoreError('Live provider returned an unavailable response.')
                if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                    raise StoreError('Unsupported provider response encoding.')
                if int(response.headers.get('content-length', '0')) > MAX_BYTES:
                    raise StoreError('Provider response exceeded the size limit.')
                body = bytearray()
                for chunk in response.iter_raw():
                    if time.monotonic() - started > MAX_SECONDS or len(body) + len(chunk) > MAX_BYTES:
                        raise StoreError('Provider response exceeded its budget.')
                    body.extend(chunk)
                if time.monotonic() - started > MAX_SECONDS:
                    raise StoreError('Provider response exceeded its budget.')
        result = json.loads(body)
        if not isinstance(result, dict):
            raise ValueError
        return result
    except (httpx.HTTPError, ValueError, OSError, RecursionError, UnicodeError):
        raise StoreError('Live provider observation unavailable.') from None


def integer(value):
    return value if type(value) is int and -(2**63) <= value < 2**63 else None


def boolean(value):
    return value if type(value) is bool else None


def enum(value, choices):
    return value if isinstance(value, str) and value in choices else None


def finite(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


class LiveConnectors:
    def __init__(self, store, config: LiveConfig):
        self.store, self.config = store, config

    def observe(self, incident_id):
        incident = self.store.get_incident(incident_id)
        binding = self.config.bindings.get(incident_id)
        if binding is None or (incident['source'], incident['resource']) != (binding.source, binding.resource):
            raise StoreError('No matching live provider binding for this incident.')
        endpoint = self.config.endpoints[binding.provider]
        try:
            if binding.provider == 'docker':
                observed = self._docker(endpoint, binding)
            elif binding.provider == 'jenkins':
                observed = self._jenkins(endpoint, binding)
            elif binding.provider == 'prometheus':
                observed = self._prometheus(endpoint, binding)
            else:
                observed = self._kubernetes(endpoint, binding)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
            raise StoreError('Provider response did not match the expected schema.') from None
        # Check that the persisted source/resource binding still agrees after I/O.
        latest = self.store.get_incident(incident_id)
        if (latest['source'], latest['resource']) != (binding.source, binding.resource):
            raise StoreError('Incident binding changed during observation.')
        return {'incident_id': incident_id, 'provider': binding.provider,
            'observed_at': datetime.now(timezone.utc).isoformat(),
            'observation': observed,
            'note': 'Live read of the configured identity; not proof of root cause or recovery.'}

    @staticmethod
    def _docker(endpoint, b):
        cid = b.identity['container_id']
        data = get_json(endpoint, '/containers/' + cid + '/json')
        if data.get('Id') != cid or data.get('Name') != '/' + b.resource:
            raise StoreError('Container identity mismatch.')
        state = data['State']
        health = state.get('Health') or {}
        return {'status': enum(state.get('Status'), ('created', 'running', 'paused', 'restarting', 'removing', 'exited', 'dead')),
            'running': boolean(state.get('Running')), 'oom_killed': boolean(state.get('OOMKilled')),
            'exit_code': integer(state.get('ExitCode')), 'restart_count': integer(data.get('RestartCount')),
            'health': enum(health.get('Status'), ('starting', 'healthy', 'unhealthy'))}

    @staticmethod
    def _jenkins(endpoint, b):
        number = b.identity['build_number']
        path = ''.join('/job/' + quote(s, safe='') for s in b.resource.split('/'))
        data = get_json(endpoint, path + f'/{number}/api/json',
            {'tree': 'number,result,building,duration,timestamp'})
        if type(data.get('number')) is not int or data['number'] != number:
            raise StoreError('Build identity mismatch.')
        return {'build_number': number, 'building': boolean(data.get('building')),
            'result': enum(data.get('result'), ('SUCCESS', 'FAILURE', 'UNSTABLE', 'ABORTED', 'NOT_BUILT')),
            'duration_ms': integer(data.get('duration')), 'timestamp_ms': integer(data.get('timestamp'))}

    @staticmethod
    def _prometheus(endpoint, b):
        labels = b.identity['labels']
        selector = 'ALERTS{' + ','.join(k + '=' + json.dumps(v, ensure_ascii=False) for k, v in sorted(labels.items())) + '}'
        payload = get_json(endpoint, '/api/v1/query', {'query': selector, 'timeout': '2s'})
        if payload.get('status') != 'success' or payload.get('warnings') or payload.get('infos'):
            raise StoreError('Prometheus query did not return an unqualified success.')
        data = payload['data']
        rows = data['result']
        if data.get('resultType') != 'vector' or not isinstance(rows, list) or len(rows) > 1:
            raise StoreError('Prometheus series identity is ambiguous.')
        if not rows:
            return {'sample_present': False, 'value': None, 'sample_timestamp': None}
        row = rows[0]
        if row.get('metric') != {'__name__': 'ALERTS', **labels}:
            raise StoreError('Prometheus label identity mismatch.')
        pair = row['value']
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError
        value, timestamp = finite(pair[1]), finite(pair[0])
        if value is None or timestamp is None:
            raise StoreError('Invalid Prometheus sample.')
        return {'sample_present': True, 'value': value, 'sample_timestamp': timestamp,
            'alert_state': labels['alertstate']}

    @staticmethod
    def _kubernetes(endpoint, b):
        identity = b.identity
        data = get_json(endpoint, '/api/v1/namespaces/' + identity['namespace'] + '/pods/' + identity['pod'])
        meta, status = data['metadata'], data['status']
        if any(meta.get(key) != identity[name] for key, name in
                [('namespace', 'namespace'), ('name', 'pod'), ('uid', 'uid')]):
            raise StoreError('Pod identity mismatch.')
        conditions = status.get('conditions') or []
        ready = [c.get('status') for c in conditions if c.get('type') == 'Ready']
        containers = status.get('containerStatuses') or []
        counts = [integer(c.get('restartCount')) for c in containers]
        return {'phase': enum(status.get('phase'), ('Pending', 'Running', 'Succeeded', 'Failed', 'Unknown')),
            'ready': ready[0] == 'True' if len(ready) == 1 and ready[0] in ('True', 'False') else None,
            'container_count': len(containers),
            'restart_count': sum(counts) if all(c is not None and c >= 0 for c in counts) else None}
