import os
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.incidents.models import Incident
from apps.mcp.standard_client import collect, exchange, EvidenceError, normalize
from .diagnostic_jobs import diagnose_job
from .models import DiagnosticJob

SCOPE = {'source': 'docker', 'resource': 'api', 'status': 'open',
    'severity': 'high', 'occurrences': 1}
INCIDENT = {'id': 42, 'source': 'docker', 'resource': 'api',
    'status': 'open', 'severity': 'high', 'occurrence_count': 1}
FRESHNESS = {'incident_id': 42, 'heartbeats': [{'source': 'docker',
    'last_success': '2026-01-01T00:00:00+00:00', 'age_seconds': 5}]}
STORED = {'incident_id': 42, 'source': 'docker', 'resource': 'api',
    'observation': {'container_name': 'api', 'status': 'running',
        'cpu_percent': 12.0, 'oom_killed': False, 'SECRET': 'do not copy'}}


def result(data=None, error=False):
    return SimpleNamespace(isError=error, structuredContent=data)


class ExchangeTests(IsolatedAsyncioTestCase):
    def session(self):
        session = Mock()
        session.initialize = AsyncMock()
        session.list_tools = AsyncMock(return_value=SimpleNamespace(tools=[
            SimpleNamespace(name=name) for name in ('get_incident', 'get_source_freshness',
                'get_resource_observation', 'get_live_observation', 'unexpected_write')]))
        session.call_tool = AsyncMock()
        return session

    async def test_fixed_calls_projection_and_recheck(self):
        session = self.session()
        session.call_tool.side_effect = [result(INCIDENT), result(FRESHNESS), result(STORED), result(INCIDENT)]
        bundle = await exchange(session, 42, SCOPE, None)
        self.assertEqual(bundle['status'], 'ok')
        self.assertEqual(bundle['observations']['get_resource_observation']['status'], 'running')
        self.assertNotIn('SECRET', str(bundle))
        self.assertEqual([c.args[0] for c in session.call_tool.call_args_list],
            ['get_incident', 'get_source_freshness', 'get_resource_observation', 'get_incident'])
        self.assertTrue(all(c.kwargs['arguments'] == {'incident_id': 42}
            for c in session.call_tool.call_args_list))

    async def test_wrong_incident_denied_before_observation(self):
        session = self.session()
        session.call_tool.return_value = result({**INCIDENT, 'id': 43})
        with self.assertRaises(EvidenceError):
            await exchange(session, 42, SCOPE, 'docker')
        self.assertEqual(session.call_tool.await_count, 1)

    async def test_changed_occurrence_discards_batch(self):
        session = self.session()
        session.call_tool.side_effect = [result(INCIDENT), result(FRESHNESS), result(STORED),
            result({**INCIDENT, 'occurrence_count': 2})]
        with self.assertRaises(EvidenceError):
            await exchange(session, 42, SCOPE, None)

    async def test_partial_and_live_provider_mismatch(self):
        session = self.session()
        session.call_tool.side_effect = [result(INCIDENT), result(FRESHNESS), result(error=True),
            result({'incident_id': 42, 'provider': 'jenkins', 'observation': {}}), result(INCIDENT)]
        bundle = await exchange(session, 42, SCOPE, 'docker')
        self.assertEqual(bundle['status'], 'partial')
        self.assertEqual(bundle['missing'], ['get_resource_observation', 'get_live_observation'])
        self.assertEqual(list(bundle['observations']), ['get_source_freshness'])

    async def test_live_valid_and_unexpected_fields_ignored(self):
        session = self.session()
        live = {'incident_id': 42, 'provider': 'docker',
            'observed_at': '2026-01-01T00:00:00+00:00',
            'observation': {'running': True, 'status': 'running', 'password': 'SECRET'}}
        session.call_tool.side_effect = [result(INCIDENT), result(FRESHNESS), result(STORED), result(live), result(INCIDENT)]
        bundle = await exchange(session, 42, SCOPE, 'docker')
        self.assertEqual(bundle['status'], 'ok')
        self.assertTrue(bundle['observations']['get_live_observation']['data']['running'])
        self.assertNotIn('SECRET', str(bundle))

    def test_wrong_resource_and_nonfinite_values_rejected(self):
        for row in ({**STORED, 'resource': 'other'},
                {**STORED, 'observation': {**STORED['observation'], 'cpu_percent': float('nan')}},
                {**STORED, 'observation': {**STORED['observation'], 'status': 'instruction'}}):
            with self.assertRaises(EvidenceError):
                normalize('get_resource_observation', row, 42, SCOPE, None)

    def test_config_failure_is_generic_and_hosted_skips(self):
        with patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': ''}), patch(
                'apps.mcp.standard_client.child_config', side_effect=ValueError('SECRET')):
            self.assertEqual(collect(42, SCOPE)['status'], 'unavailable')
        with patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': 'hosted'}), patch(
                'apps.mcp.standard_client.child_config') as config:
            self.assertEqual(collect(42, SCOPE)['status'], 'not_configured')
            config.assert_not_called()


@override_settings(OPSHUB_DJANGO_UI_ENABLED=True, OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True,
                   OPSHUB_DIAGNOSTIC_MCP_ENABLED=True)
class JobEvidenceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('mcp-operator', is_staff=True)
        self.user.user_permissions.add(Permission.objects.get(codename='add_diagnosticjob',
            content_type__app_label='dashboard'))
        now = timezone.now()
        self.incident = Incident.objects.create(fingerprint='mcp-job', source='docker', resource='api',
            title='Stopped', severity='high', first_seen=now, last_seen=now)
        self.job = DiagnosticJob.objects.create(owner=self.user, incident=self.incident, question='Check')
        self.client.force_login(self.user)

    def test_job_persists_independent_evidence_even_offline(self):
        evidence = {'status': 'ok', 'observations': {'get_resource_observation': {'status': 'running'}}, 'missing': []}
        with patch('apps.mcp.standard_client.collect', return_value=evidence) as read, patch(
                'apps.dashboard.diagnostic_jobs.diagnose',
                return_value={'engine_status': 'offline', 'mcp_evidence': {'fake': 'model'}}) as diagnose:
            report = diagnose_job(self.job.pk)
        self.assertEqual(read.call_args.args[0], self.incident.pk)
        self.assertEqual(read.call_args.args[1]['resource'], 'api')
        self.assertEqual(diagnose.call_args.kwargs['mcp_evidence'], evidence)
        self.assertFalse(diagnose.call_args.kwargs['allow_remediation'])
        self.assertEqual(report['mcp_evidence'], evidence)
        self.job.result = report
        self.job.status = 'complete'
        self.job.save(update_fields=['result', 'status'])
        self.assertContains(self.client.get(reverse('dashboard:diagnostic_detail', args=[self.job.pk])),
            'Standard MCP observations')

    def test_general_chat_or_disabled_never_calls_mcp(self):
        with patch('apps.mcp.standard_client.collect') as read, patch(
                'apps.dashboard.diagnostic_jobs.diagnose', return_value={'engine_status': 'ok'}) as diagnose:
            with override_settings(OPSHUB_DIAGNOSTIC_MCP_ENABLED=False):
                diagnose_job(self.job.pk)
            self.job.incident = None
            self.job.save(update_fields=['incident'])
            diagnose_job(self.job.pk)
            read.assert_not_called()
            self.assertNotIn('mcp_evidence', diagnose.call_args.kwargs)

    def test_permission_revoked_during_read_prevents_inference(self):
        def revoke(*args):
            self.user.user_permissions.clear()
            return {'status': 'ok', 'observations': {}, 'missing': []}
        with patch('apps.mcp.standard_client.collect', side_effect=revoke), patch(
                'apps.dashboard.diagnostic_jobs.diagnose') as diagnose:
            with self.assertRaises(PermissionError):
                diagnose_job(self.job.pk)
            diagnose.assert_not_called()
