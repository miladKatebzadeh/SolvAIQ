import json
import time
import tempfile
import os
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

import anyio
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from starlette.testclient import TestClient

from .config import Config
from .http_auth import HTTPConfig, ClientPolicy, JWTVerifier, ScopeResolver, RateBudget, READ, LIVE
from .http_server import create_http_app
from .live_config import LiveConfig
from .store import StoreError

ISSUER = 'https://identity.example.test/'
RESOURCE = 'https://mcp.example.test/mcp'


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.config = HTTPConfig(ISSUER, RESOURCE, cls.key.public_key(),
            {'alpha': ClientPolicy((42,), False), 'beta': ClientPolicy((57,), True)})
        cls.database = Config('unused', (42, 57))
        cls.live = LiveConfig({}, {})

    def token(self, client='alpha', **overrides):
        now = int(time.time())
        claims = {'iss': ISSUER, 'aud': RESOURCE, 'sub': client, 'client_id': client,
            'scope': READ, 'iat': now, 'exp': now + 300}
        claims.update(overrides)
        return jwt.encode(claims, self.key, algorithm='RS256', headers={'typ': 'at+jwt'})

    def test_signed_access_tokens_only(self):
        verifier = JWTVerifier(self.config)
        self.assertEqual(anyio.run(verifier.verify_token, self.token()).client_id, 'alpha')
        now = int(time.time())
        for token in [self.token(aud='https://other.test/mcp'), self.token(iss='https://other.test/'),
                self.token(exp=now-1), self.token(exp=now+1000), self.token(client='unknown'),
                self.token(sub='human'), self.token(aud=[RESOURCE, 'https://other.test/']),
                jwt.encode({'sub':'alpha'}, 'not-an-rsa-key', algorithm='HS256'),
                'invalid']:
            self.assertIsNone(anyio.run(verifier.verify_token, token))

    def test_config_strict_subset_and_public_key(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'key.pem'
            path.write_bytes(self.key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo))
            env = {'OPSHUB_MCP_HTTP_ENABLED':'1', 'OPSHUB_MCP_HTTP_ISSUER':ISSUER,
                'OPSHUB_MCP_HTTP_RESOURCE':RESOURCE, 'OPSHUB_MCP_HTTP_PUBLIC_KEY':str(path),
                'OPSHUB_MCP_HTTP_CLIENTS':json.dumps({'alpha':{'incident_ids':[42], 'allow_live':False}})}
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(HTTPConfig.from_env((42, 57)).clients['alpha'].incident_ids, (42,))
                with self.assertRaises(ValueError):
                    HTTPConfig.from_env((57,))
                with patch.dict(os.environ, {'OPSHUB_MCP_HTTP_RESOURCE':'http://mcp.example.test/mcp'}):
                    with self.assertRaises(ValueError):
                        HTTPConfig.from_env((42,))
                with patch.dict(os.environ, {'OPSHUB_MCP_HTTP_ENABLED':'0'}):
                    with self.assertRaises(ValueError):
                        HTTPConfig.from_env((42,))

    def test_scope_and_live_permission(self):
        resolver = ScopeResolver(self.config, self.database, self.live)
        with patch('opshub_mcp.http_auth.get_access_token', return_value=None):
            with self.assertRaises(StoreError):
                resolver()
        for name in ('alpha', 'beta'):
            token = anyio.run(JWTVerifier(self.config).verify_token, self.token(name, scope=READ+' '+LIVE))
            with patch('opshub_mcp.http_auth.get_access_token', return_value=token):
                store = resolver()
                self.assertEqual(store.config.incident_ids, self.config.clients[name].incident_ids)
                with self.assertRaises(StoreError):
                    store._authorized(999)
                if name == 'alpha':
                    with self.assertRaises(StoreError):
                        resolver(live=True)
                else:
                    self.assertEqual(resolver(live=True).store.config.incident_ids, (57,))

    def test_fixed_bucket(self):
        bucket = RateBudget(2, 30)
        self.assertTrue(bucket.take())
        self.assertTrue(bucket.take())
        self.assertFalse(bucket.take())

    def test_http_auth_metadata_host_origin_body_and_scope(self):
        app = create_http_app(self.database, self.live, self.config)
        with TestClient(app, base_url='https://mcp.example.test') as client:
            headers = {'Accept':'application/json, text/event-stream',
                'MCP-Protocol-Version':'2025-11-25'}
            message = {'jsonrpc':'2.0', 'id':1, 'method':'tools/list', 'params':{}}
            denied = client.post('/mcp', json=message, headers=headers)
            self.assertEqual(denied.status_code, 401)
            self.assertIn('resource_metadata', denied.headers['www-authenticate'])
            metadata = client.get('/.well-known/oauth-protected-resource/mcp')
            self.assertEqual(metadata.status_code, 200)
            self.assertEqual(metadata.json()['resource'], RESOURCE)
            self.assertIn(ISSUER, metadata.json()['authorization_servers'])
            invalid = client.post('/mcp', json=message, headers={**headers,
                'Authorization':'Bearer '+self.token(aud='https://other.test/mcp')})
            self.assertEqual(invalid.status_code, 401)
            forbidden = client.post('/mcp', json=message, headers={**headers,
                'Authorization':'Bearer '+self.token(scope='other')})
            self.assertEqual(forbidden.status_code, 403)
            good = {**headers, 'Authorization':'Bearer '+self.token()}
            self.assertEqual(client.post('/mcp', json=message, headers={**good,'Host':'other.test'}).status_code,421)
            self.assertEqual(client.post('/mcp', json=message, headers={**good,'Origin':'https://evil.test'}).status_code,403)
            self.assertEqual(client.post('/mcp', content=b'x'*65537, headers=good).status_code,413)
            response = client.post('/mcp', json=message, headers=good)
            self.assertEqual(response.status_code,200,response.text)
            self.assertNotIn('mcp-session-id', response.headers)
            self.assertIn('get_incident', {t['name'] for t in response.json()['result']['tools']})
            # Exercise real SDK auth context inside separate HTTP calls.
            def scoped_read(store, incident_id):
                store._authorized(incident_id)
                return {'id': incident_id}
            with patch('opshub_mcp.store.Store.get_incident', autospec=True, side_effect=scoped_read):
                for name, incident_id, error in [('alpha',42,False), ('beta',57,False),
                        ('alpha',57,True), ('beta',42,True)]:
                    call = {'jsonrpc':'2.0','id':2,'method':'tools/call',
                        'params':{'name':'get_incident','arguments':{'incident_id':incident_id}}}
                    response = client.post('/mcp', json=call, headers={**headers,
                        'Authorization':'Bearer '+self.token(name)})
                    self.assertEqual(response.status_code,200,response.text)
                    self.assertEqual(response.json()['result'].get('isError',False),error)


    def test_actual_sdk_client_stateless_http(self):
        import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        app = create_http_app(self.database, self.live, self.config)

        async def run():
            with anyio.fail_after(20):
                async with app.app.router.lifespan_context(app.app):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                            headers={'Authorization':'Bearer '+self.token()}) as client:
                        async with streamable_http_client(RESOURCE, http_client=client) as (read, write, session_id):
                            async with ClientSession(read, write) as session:
                                await session.initialize()
                                tools = (await session.list_tools()).tools
                                self.assertIn('get_incident', {t.name for t in tools})
                                self.assertIsNone(session_id())
                                denied = await session.call_tool('get_incident', {'incident_id':57})
                                self.assertTrue(denied.isError)
        anyio.run(run)
