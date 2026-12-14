import os
import json
import time
import unittest
import uuid
from unittest.mock import Mock, patch

from redis.exceptions import ConnectionError
from starlette.testclient import TestClient

from .config import Config
from .governance import Governance, GovernanceConfig, ToolPolicy, REQUEST_ID, QUOTA_SCRIPT
from .http_auth import ClientPolicy, HTTPConfig, READ, LIVE
from .http_server import create_http_app
from .live_config import LiveConfig
from .store import StoreError
from .test_http import ISSUER, RESOURCE


class GovernanceTests(unittest.TestCase):
    def setUp(self):
        self.http = Mock()
        self.http.resource = RESOURCE
        self.http.clients = {'alpha': ClientPolicy((42,), False)}
        self.config = GovernanceConfig('unused', 'redis://unused', 'test',
            {'alpha': ToolPolicy(frozenset({'get_incident'}), 2)})
        self.audit, self.redis, self.resolver = Mock(), Mock(), Mock()
        self.redis.eval.return_value = 1
        self.governance = Governance(self.config, self.http, self.resolver, audit=self.audit, redis=self.redis)
        self.token = Mock(client_id='alpha', scopes=[READ], resource=RESOURCE, expires_at=time.time()+300)
        self.auth = patch('opshub_mcp.governance.get_access_token', return_value=self.token)
        self.auth.start()
        self.addCleanup(self.auth.stop)
        self.operation = Mock(return_value={'id':42, 'SECRET':'never audited'})

    def phases(self):
        return [c.args[4] for c in self.audit.append.call_args_list]

    def test_admission_and_terminal_event_share_call_id(self):
        self.assertEqual(self.governance.invoke('get_incident', 42, self.operation)['id'],42)
        self.assertEqual(self.phases(), ['started','success'])
        calls = self.audit.append.call_args_list
        self.assertEqual(calls[0].args[0], calls[1].args[0])
        self.assertNotIn('SECRET', str(calls))
        self.resolver.assert_called_once_with(live=False, local_limit=False)

    def test_denials_precede_provider_and_hide_unapproved_id(self):
        for tool, pk in [('get_incident',57), ('get_source_freshness',42), ('get_live_observation',42)]:
            with self.assertRaises(StoreError):
                self.governance.invoke(tool, pk, self.operation)
        self.assertEqual(self.phases(), ['denied']*3)
        self.assertIsNone(self.audit.append.call_args_list[0].args[3])
        self.operation.assert_not_called()
        self.redis.eval.assert_not_called()

    def test_redis_failure_and_exhaustion_fail_closed(self):
        self.redis.eval.side_effect = ConnectionError('secret')
        with self.assertRaises(StoreError):
            self.governance.invoke('get_incident',42,self.operation)
        self.assertEqual(self.audit.append.call_args.args[5], 'quota_unavailable')
        self.redis.eval.side_effect = None
        self.redis.eval.return_value = 0
        with self.assertRaises(StoreError):
            self.governance.invoke('get_incident',42,self.operation)
        self.assertEqual(self.audit.append.call_args.args[5], 'rate_limit')
        self.operation.assert_not_called()

    def test_audit_failure_before_and_after_operation(self):
        self.audit.append.side_effect = StoreError('audit unavailable')
        with self.assertRaises(StoreError):
            self.governance.invoke('get_incident',42,self.operation)
        self.operation.assert_not_called()
        self.audit.append.side_effect = [None, StoreError('audit unavailable')]
        with self.assertRaises(StoreError):
            self.governance.invoke('get_incident',42,self.operation)
        self.operation.assert_called_once()

    def test_operation_failure_is_sanitized(self):
        self.operation.side_effect = RuntimeError('sensitive error')
        with self.assertRaisesRegex(StoreError, 'MCP operation unavailable'):
            self.governance.invoke('get_incident',42,self.operation)
        self.assertEqual(self.phases(), ['started','error'])
        self.assertNotIn('sensitive error', str(self.audit.append.call_args_list))

    def test_config_requires_explicit_policy_for_every_client(self):
        self.http.issuer = ISSUER
        db = Config('host=localhost dbname=test user=reader',(42,))
        env = {'OPSHUB_MCP_GOVERNANCE_ENABLED':'1',
            'OPSHUB_MCP_AUDIT_DSN':'host=localhost dbname=test user=writer',
            'OPSHUB_MCP_GOVERNANCE_REDIS_URL':'redis://localhost/0',
            'OPSHUB_MCP_TOOL_POLICIES':json.dumps({'alpha':{'tools':['get_incident'],'per_minute':3}})}
        with patch.dict(os.environ,env,clear=True):
            self.assertEqual(GovernanceConfig.from_env(self.http,db).policies['alpha'].per_minute,3)
            for invalid in ({}, {'alpha':{'tools':['execute_command'],'per_minute':1}},
                    {'alpha':{'tools':['get_live_observation'],'per_minute':1}},
                    {'alpha':{'tools':['get_incident'],'per_minute':True}}):
                with patch.dict(os.environ,{'OPSHUB_MCP_TOOL_POLICIES':json.dumps(invalid)}):
                    with self.assertRaises(ValueError):
                        GovernanceConfig.from_env(self.http,db)
            with patch.dict(os.environ,{'OPSHUB_MCP_AUDIT_DSN':db.dsn}):
                with self.assertRaises(ValueError):
                    GovernanceConfig.from_env(self.http,db)


class GovernedHTTPTests(unittest.TestCase):
    def test_sdk_http_policy_and_request_correlation(self):
        from .test_http import HTTPTests
        HTTPTests.setUpClass()
        fixture = HTTPTests()
        config = GovernanceConfig('unused','redis://unused','test',{
            'alpha':ToolPolicy(frozenset({'get_incident'}),3),
            'beta':ToolPolicy(frozenset(),3)})
        audit, redis = Mock(), Mock()
        redis.eval.return_value = 1
        request_ids = []
        audit.append.side_effect = lambda *a: request_ids.append(REQUEST_ID.get())
        with patch('opshub_mcp.governance.AuditWriter',return_value=audit), patch(
                'opshub_mcp.governance.Redis.from_url',return_value=redis):
            app = create_http_app(fixture.database, fixture.live, fixture.config, config)
        headers = {'Accept':'application/json, text/event-stream',
            'MCP-Protocol-Version':'2025-11-25','Authorization':'Bearer '+fixture.token(),
            'X-Request-ID':'spoofed'}
        def call(tool):
            return {'jsonrpc':'2.0','id':1,'method':'tools/call',
                'params':{'name':tool,'arguments':{'incident_id':42}}}
        with TestClient(app,base_url='https://mcp.example.test') as client, patch(
                'opshub_mcp.store.Store.get_incident',return_value={'id':42}) as read:
            result = client.post('/mcp',json=call('get_incident'),headers=headers)
            self.assertEqual(result.status_code,200,result.text)
            self.assertFalse(result.json()['result'].get('isError',False))
            self.assertEqual(request_ids,[result.headers['x-request-id']]*2)
            self.assertNotEqual(result.headers['x-request-id'],'spoofed')
            denied = client.post('/mcp',json=call('get_source_freshness'),headers=headers)
            self.assertTrue(denied.json()['result']['isError'])
            read.assert_called_once()
            self.assertEqual(audit.append.call_args.args[5],'tool_policy')
