"""Read-only workflow bridge: actual HTTP SDK, PostgreSQL and Redis in CI."""
import os
import time
import unittest
import uuid
from unittest.mock import Mock, patch

from starlette.testclient import TestClient
from .config import Config
from .governance import Governance, GovernanceConfig, ToolPolicy, WORKFLOW_SCOPE
from .http_auth import ClientPolicy, READ
from .http_server import create_http_app
from .live_config import LiveConfig
from .server import create_server
from .store import Store, StoreError


class BridgePolicyTests(unittest.TestCase):
    def test_no_ungoverned_registration(self):
        with self.assertRaises(ValueError):
            create_server(Mock(), enable_workflow=True)

    def test_additional_scope_is_required_before_io(self):
        http = Mock(resource='https://mcp.example.test/mcp', clients={'alpha': ClientPolicy((42,), False)})
        config = GovernanceConfig('unused', 'redis://unused', 'test',
            {'alpha': ToolPolicy(frozenset({'get_remediation_status'}), 3)}, True)
        audit, redis, resolver = Mock(), Mock(), Mock()
        redis.eval.return_value = 1
        guard = Governance(config, http, resolver, audit=audit, redis=redis)
        token = Mock(client_id='alpha', scopes=[READ], resource=http.resource, expires_at=time.time()+300)
        operation = Mock()
        with patch('opshub_mcp.governance.get_access_token', return_value=token):
            with self.assertRaises(StoreError):
                guard.invoke('get_remediation_status', 42, operation)
            self.assertEqual(audit.append.call_args.args[5], 'workflow_scope')
            operation.assert_not_called()
            redis.eval.assert_not_called()
            token.scopes.append(WORKFLOW_SCOPE)
            guard.invoke('get_remediation_status', 42, operation)
            operation.assert_called_once()
            with self.assertRaises(StoreError):
                guard.invoke('get_remediation_status', 57, operation)
            self.assertEqual(audit.append.call_args.args[5], 'incident_scope')
            self.assertIsNone(audit.append.call_args.args[3])


@unittest.skipUnless(os.getenv('OPSHUB_MCP_TEST') == '1', 'Requires disposable PostgreSQL and Redis')
class BridgeIntegrationTests(unittest.TestCase):
    def test_governed_http_workflow_projection_and_redaction(self):
        import django
        import psycopg2
        from datetime import timedelta
        from dataclasses import replace
        from .test_http import HTTPTests
        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
        django.setup()
        from django.contrib.auth import get_user_model
        from django.utils import timezone
        from apps.dashboard.models import DiagnosticJob, RemediationPlan, PlanEvent, RecoveryCheck
        from apps.incidents.models import Incident
        from apps.dashboard.workflow import incident_scope
        now = timezone.now()
        user = get_user_model().objects.create_user('bridge-ci-operator')
        incident = Incident.objects.create(fingerprint='bridge-ci', source='docker',
            resource='bridge-api', title='Bridge fixture', severity='high', first_seen=now, last_seen=now)
        other = Incident.objects.create(fingerprint='bridge-denied', source='docker',
            resource='private', title='Denied fixture', severity='high', first_seen=now, last_seen=now)
        reader = Config(os.environ['OPSHUB_MCP_DB_DSN'], (incident.pk,))
        self.assertIsNone(Store(reader).get_remediation_status(incident.pk)['plan'])
        with self.assertRaises(StoreError):
            Store(reader).get_remediation_status(other.pk)
        job = DiagnosticJob.objects.create(owner=user, incident=incident, question='SECRET')
        plan = RemediationPlan.objects.create(job=job, incident=incident, owner=user,
            scope=incident_scope(incident), state='approved', schema_version=2,
            report_snapshot={'secret':'SECRET'}, steps='SECRET', rollback='SECRET',
            verification='SECRET', digest='a'*64, expires_at=now+timedelta(minutes=10))
        # The optional grant is projection-only, never a grant on the plan table.
        with psycopg2.connect(reader.dsn) as conn:
            with conn.cursor() as c:
                with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
                    c.execute('SELECT steps FROM public.dashboard_remediationplan')
                conn.rollback()
                with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
                    c.execute("UPDATE public.dashboard_remediationplan SET state='approved' WHERE FALSE")
                conn.rollback()

        HTTPTests.setUpClass()
        fixture = HTTPTests()
        http = replace(fixture.config, clients={'alpha': ClientPolicy((incident.pk,), False)})
        config = GovernanceConfig(os.environ['OPSHUB_MCP_TEST_AUDIT_DSN'],
            os.environ['OPSHUB_MCP_TEST_QUOTA_REDIS'], uuid.uuid4().hex,
            {'alpha': ToolPolicy(frozenset({'get_remediation_status'}), 20)}, True)
        app = create_http_app(reader, LiveConfig({}, {}), http, config)
        with TestClient(app, base_url='https://mcp.example.test') as client:
            def call(method, params, scope):
                return client.post('/mcp', json={'jsonrpc':'2.0','id':1,'method':method,'params':params},
                    headers={'Accept':'application/json, text/event-stream','MCP-Protocol-Version':'2025-11-25',
                        'Authorization':'Bearer '+fixture.token(scope=scope)})
            def observe(pk, scope=READ+' '+WORKFLOW_SCOPE):
                response = call('tools/call', {'name':'get_remediation_status','arguments':{'incident_id':pk}}, scope)
                self.assertEqual(response.status_code,200,response.text)
                return response
            response = call('tools/list', {}, READ+' '+WORKFLOW_SCOPE)
            names = {row['name'] for row in response.json()['result']['tools']}
            self.assertIn('get_remediation_status', names)
            self.assertNotIn('execute_remediation', names)
            self.assertTrue(observe(incident.pk, READ).json()['result']['isError'])
            self.assertTrue(observe(other.pk).json()['result']['isError'])
            response = observe(incident.pk)
            result = response.json()['result']['structuredContent']
            self.assertEqual(result['plan']['effective_state'],'approved')
            self.assertFalse(result['execution_authorized'])
            self.assertNotIn('SECRET', response.text)
            self.assertNotIn('a'*64,response.text)
            # A stored approved state is not permission: expiry and scope
            # changes are displayed without modifying the authoritative plan.
            RemediationPlan.objects.filter(pk=plan.pk).update(expires_at=now-timedelta(seconds=1))
            self.assertEqual(observe(incident.pk).json()['result']['structuredContent']['plan']['effective_state'],'expired')
            RemediationPlan.objects.filter(pk=plan.pk).update(expires_at=now+timedelta(minutes=5))
            Incident.objects.filter(pk=incident.pk).update(occurrence_count=2)
            self.assertEqual(observe(incident.pk).json()['result']['structuredContent']['plan']['effective_state'],'invalidated')
            plan.refresh_from_db()
            self.assertEqual(plan.state,'approved')
            # Expose the recorded verification status, never the raw evidence.
            report = PlanEvent.objects.create(plan=plan, actor='SECRET', from_state='manual',
                to_state='verify', note='SECRET', digest=plan.digest)
            RecoveryCheck.objects.create(plan=plan, report=report, checked_at=now,
                deadline=now+timedelta(minutes=30), status='recovered', samples=['SECRET'])
            RemediationPlan.objects.filter(pk=plan.pk).update(state='verify')
            response = observe(incident.pk)
            result = response.json()['result']['structuredContent']
            self.assertEqual(result['plan']['recorded_recovery_status'],'recovered')
            self.assertFalse(result['execution_authorized'])
            self.assertNotIn('SECRET', response.text)
            request_id = response.headers['x-request-id']
        from apps.audit.models import MCPCallEvent
        events = MCPCallEvent.objects.filter(request_id=request_id, tool='get_remediation_status')
        self.assertCountEqual(list(events.values_list('phase',flat=True)), ['started','success'])
        self.assertEqual(events.values('call_id').distinct().count(),1)
