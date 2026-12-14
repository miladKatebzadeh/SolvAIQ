import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from .connectors import LiveConnectors, get_json, MAX_BYTES
from .live_config import Endpoint, LiveConfig, parse_binding, origin
from .store import StoreError

CID = 'a' * 64
UID = 'c0a80101-1234-4abc-8def-123456789abc'


def entry(provider, resource, identity, source=None):
    return {'provider': provider, 'source': source or provider, 'resource': resource, 'identity': identity}


def binding(provider='docker'):
    entries = {
        'docker': entry('docker', 'api', {'container_id': CID}),
        'jenkins': entry('jenkins', 'team/build', {'build_number': 12}),
        'prometheus': entry('prometheus', 'HighCPU', {'labels': {
            'alertname': 'HighCPU', 'alertstate': 'firing', 'instance': 'api:9090'}}),
        'kubernetes': entry('kubernetes', 'api', {'namespace': 'default', 'pod': 'api-123', 'uid': UID}, 'docker'),
    }
    return parse_binding(entries[provider])


class ConfigTests(unittest.TestCase):
    def test_default_off_and_explicit_bindings(self):
        env = {'OPSHUB_MCP_LIVE_ENABLED': '1', 'OPSHUB_MCP_LIVE_BINDINGS': json.dumps({
            '42': entry('docker', 'api', {'container_id': CID})}),
            'OPSHUB_MCP_DOCKER_URL': 'https://docker.example.internal'}
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(LiveConfig.from_env((42,)).bindings)
        with patch.dict(os.environ, env, clear=True):
            config = LiveConfig.from_env((42,))
            self.assertEqual(config.bindings[42].identity['container_id'], CID)
            with self.assertRaises(ValueError):
                LiveConfig.from_env((43,))
            for invalid in ('http://docker.example.internal', 'https://user:pass@host', 'https://host/../x',
                            'https://host/%2e%2e', 'https://host/?q=x', 'https://host/#fragment'):
                with patch.dict(os.environ, {'OPSHUB_MCP_DOCKER_URL': invalid}):
                    with self.assertRaises(ValueError):
                        LiveConfig.from_env((42,))
            with patch.dict(os.environ, {'OPSHUB_MCP_DOCKER_URL': 'http://127.0.0.1:1234',
                    'OPSHUB_MCP_ALLOW_LOOPBACK_HTTP': '1', 'OPSHUB_MCP_DOCKER_TOKEN': 'secret'}):
                with self.assertRaises(ValueError):
                    LiveConfig.from_env((42,))

    def test_strict_identities(self):
        for bad in [
            entry('docker', 'api', {'container_id': 'short'}),
            entry('jenkins', 'team/../admin', {'build_number': 1}),
            entry('jenkins', 'build', {'build_number': True}),
            entry('prometheus', 'HighCPU', {'labels': {'alertname': 'HighCPU', 'alertstate': 'firing'}}),
            entry('prometheus', 'HighCPU', {'labels': {'alertname': 'other', 'alertstate': 'firing', 'instance': 'x'}}),
            entry('kubernetes', 'api', {'namespace': 'default', 'pod': 'api', 'uid': 'x'}, 'docker'),
            entry('docker', 'api', {'container_id': CID}, 'jenkins'),
            {**entry('docker', 'api', {'container_id': CID}), 'url': 'https://other'},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_binding(bad)


class ProjectionTests(unittest.TestCase):
    def connector(self, provider):
        b = binding(provider)
        store = Mock()
        store.get_incident.return_value = {'source': b.source, 'resource': b.resource}
        return LiveConnectors(store, LiveConfig({provider: Endpoint('https://test')}, {42: b}))

    def test_scope_and_binding_denial_before_io(self):
        service = self.connector('docker')
        with patch('opshub_mcp.connectors.get_json') as request:
            with self.assertRaises(StoreError):
                service.observe(43)
            service.store.get_incident.return_value = {'source': 'docker', 'resource': 'different'}
            with self.assertRaises(StoreError):
                service.observe(42)
            request.assert_not_called()

    def test_docker_identity_and_projection(self):
        service = self.connector('docker')
        data = {'Id': CID, 'Name': '/api', 'State': {'Status': 'exited', 'Running': False,
            'OOMKilled': True, 'ExitCode': 137}, 'RestartCount': 2,
            'Config': {'Env': ['SECRET=secret']}}
        with patch('opshub_mcp.connectors.get_json', return_value=data) as request:
            result = service.observe(42)
            self.assertEqual(result['observation']['oom_killed'], True)
            self.assertNotIn('SECRET', json.dumps(result))
            self.assertEqual(request.call_args.args[1], '/containers/' + CID + '/json')
            data['Id'] = 'b'*64
            with self.assertRaises(StoreError):
                service.observe(42)

    def test_jenkins_build_path_and_number(self):
        service = self.connector('jenkins')
        data = {'number': 12, 'result': 'FAILURE', 'building': False, 'duration': 100, 'timestamp': 12, 'actions': ['SECRET']}
        with patch('opshub_mcp.connectors.get_json', return_value=data) as request:
            result = service.observe(42)
            self.assertEqual(result['observation']['result'], 'FAILURE')
            self.assertEqual(request.call_args.args[1], '/job/team/job/build/12/api/json')
            self.assertNotIn('SECRET', json.dumps(result))
            data['number'] = 13
            with self.assertRaises(StoreError):
                service.observe(42)

    def test_prometheus_requires_exact_labels(self):
        service = self.connector('prometheus')
        labels = {'__name__': 'ALERTS', **binding('prometheus').identity['labels']}
        row = {'metric': labels, 'value': [100.0, '1']}
        data = {'status': 'success', 'data': {'resultType': 'vector', 'result': [row]}}
        with patch('opshub_mcp.connectors.get_json', return_value=data) as request:
            self.assertTrue(service.observe(42)['observation']['sample_present'])
            self.assertIn('instance="api:9090"', request.call_args.args[2]['query'])
            row['metric']['extra'] = 'unapproved'
            with self.assertRaises(StoreError):
                service.observe(42)
            data['data']['result'] = [row, row]
            with self.assertRaises(StoreError):
                service.observe(42)
            data['data']['result'] = []
            self.assertFalse(service.observe(42)['observation']['sample_present'])

    def test_kubernetes_uid_and_minimal_projection(self):
        service = self.connector('kubernetes')
        data = {'metadata': {'namespace':'default', 'name':'api-123', 'uid': UID,
            'annotations': {'secret': 'SECRET'}}, 'spec': {'containers': [{'env': ['SECRET']}]},
            'status': {'phase':'Running','conditions':[{'type':'Ready','status':'True'}],
                'containerStatuses':[{'restartCount': 2}]}}
        with patch('opshub_mcp.connectors.get_json', return_value=data) as request:
            result = service.observe(42)
            self.assertTrue(result['observation']['ready'])
            self.assertNotIn('SECRET', json.dumps(result))
            self.assertEqual(request.call_args.args[1], '/api/v1/namespaces/default/pods/api-123')
            data['metadata']['uid'] = 'different'
            with self.assertRaises(StoreError):
                service.observe(42)

    def test_binding_changes_during_observation(self):
        service = self.connector('docker')
        service.store.get_incident.side_effect = [
            {'source':'docker', 'resource':'api'}, {'source':'docker', 'resource':'changed'}]
        with patch.object(service, '_docker', return_value={'running': True}):
            with self.assertRaises(StoreError):
                service.observe(42)


class FixtureHandler(BaseHTTPRequestHandler):
    requests = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        type(self).requests.append(self.path)
        if self.path == '/redirect':
            self.send_response(302)
            self.send_header('Location', '/forbidden')
            self.end_headers()
            return
        if self.path == '/large':
            self.send_response(200)
            self.send_header('Content-Length', str(MAX_BYTES + 1))
            self.end_headers()
            return
        if self.path == '/encoded':
            self.send_response(200)
            self.send_header('Content-Encoding', 'gzip')
            self.end_headers()
            return
        if self.path == '/containers/' + CID + '/json':
            body = json.dumps({'Id': CID, 'Name': '/api', 'State': {
                'Status': 'running', 'Running': True, 'OOMKilled': False},
                'Config': {'Env': ['SECRET=secret']}}).encode()
        else:
            body = b'{"ok":true}'
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LocalHTTPTests(unittest.TestCase):
    def setUp(self):
        FixtureHandler.requests = []
        self.http = ThreadingHTTPServer(('127.0.0.1', 0), FixtureHandler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.http.shutdown)
        self.endpoint = Endpoint(f'http://127.0.0.1:{self.http.server_port}')

    def test_actual_http_no_redirect_and_size_limit(self):
        self.assertEqual(get_json(self.endpoint, '/ok'), {'ok': True})
        for path in ('/redirect', '/large', '/encoded'):
            with self.assertRaises(StoreError):
                get_json(self.endpoint, path)
        self.assertNotIn('/forbidden', FixtureHandler.requests)
