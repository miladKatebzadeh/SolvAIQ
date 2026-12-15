import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings, Client
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.collector.models import DockerMetric, SourceHeartbeat
from apps.incidents.services import incident_fingerprint
from .models import HealingAssessment, RemediationStopControl
from .test_remediation_dispatch import CONFIG, LiveFixture
from . import healing_policy as policy, remediation_dispatch as live, remediation_gateway as gateway
from .workflow import incident_scope, _digest, WorkflowConflict

RULE = {'min_score': 90, 'cooldown_minutes': 30, 'daily_budget': 2, 'failure_limit': 1}
RULES = json.dumps({'docker': {'api': RULE}})


@override_settings(**{**CONFIG, 'OPSHUB_HEALING_POLICY_ENABLED': True, 'OPSHUB_HEALING_POLICY': RULES})
class HealingTests(LiveFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.incident.fingerprint = incident_fingerprint('docker', 'api', 'container_healthcheck')
        self.incident.save(update_fields=['fingerprint'])
        self.job.result['review_scope'] = incident_scope(self.incident)
        self.job.save(update_fields=['result'])
        self.plan.scope = incident_scope(self.incident)
        self.plan.digest = _digest(self.plan)
        self.plan.save(update_fields=['scope', 'digest'])
        self.plan.events.update(digest=self.plan.digest)
        now = timezone.now()
        self.observation = {'version': 1, 'container_id': 'a'*64, 'environment': 'staging',
            'started_at': '2026-01-01T00:00:00.123456789Z',
            'inspected_at': now.isoformat(), 'restart_count': 2, 'status': 'running',
            'health': 'unhealthy', 'running': True, 'paused': False, 'restarting': False, 'oom_killed': False}
        self.metric = DockerMetric.objects.create(container_name='api', status='running',
            restart_count=2, timestamp=now,
            raw_stats={'recovery_inspect': self.observation, 'health_status': 'unhealthy'})
        SourceHeartbeat.objects.update_or_create(source='docker', defaults={'last_success': now})

    def result(self):
        return policy.evaluate(self.incident, job=self.job)

    def test_evidence_and_threshold_not_ai_confidence(self):
        self.assertEqual(self.result()['decision'], 'review_required')
        self.assertEqual(self.result()['score'], 90)
        self.assertFalse(self.result()['execution_authorized'])
        with self.settings(OPSHUB_HEALING_POLICY=json.dumps({'docker': {'api': {**RULE, 'min_score': 100}}})):
            self.assertEqual(self.result()['reason'], 'insufficient_evidence_score')

    def test_wrong_identity_stale_healthy_or_oom_blocks(self):
        for changes in ({'container_id': 'b'*64}, {'health': 'healthy'}, {'oom_killed': True},
                        {'inspected_at': (timezone.now()-timedelta(minutes=5)).isoformat()}):
            with self.subTest(changes=changes):
                DockerMetric.objects.filter(pk=self.metric.pk).update(
                    raw_stats={'recovery_inspect': {**self.observation, **changes}, 'health_status': 'unhealthy'})
                self.assertEqual(self.result()['reason'], 'no_fresh_matching_telemetry')

    def test_invalid_policy_and_emergency_stop(self):
        for raw in ('{}', 'bad', json.dumps({'docker': {'api': {**RULE, 'daily_budget': True}}}),
                    '{"docker":{"api":{},"api":{}}}'):
            with self.settings(OPSHUB_HEALING_POLICY=raw):
                self.assertEqual(self.result()['reason'], 'not_allowlisted')
        RemediationStopControl.objects.filter(pk=1).update(stopped=True)
        self.assertEqual(self.result()['reason'], 'emergency_stop')

    def test_no_current_diagnostic_and_ml_advisory(self):
        self.job.finished_at = timezone.now()-timedelta(hours=2)
        self.assertEqual(self.result()['reason'], 'no_current_diagnostic')
        self.incident.metadata = {'ml_advisory': True}
        self.assertEqual(self.result()['reason'], 'inactive_or_stale_incident')

    def test_sweep_idempotent_audit_and_no_dispatch(self):
        with patch.object(gateway, 'submit') as send:
            self.assertEqual(policy.sweep(), 1)
            self.assertEqual(policy.sweep(), 0)
            self.assertEqual(HealingAssessment.objects.count(), 1)
            self.assertEqual(AuditEvent.objects.filter(resource_type='healing_assessment').count(), 1)
            RemediationStopControl.objects.filter(pk=1).update(stopped=True)
            self.assertEqual(policy.sweep(), 1)
            self.assertEqual(HealingAssessment.objects.get().snapshot['reason'], 'emergency_stop')
            send.assert_not_called()

    def test_policy_rechecked_before_claim_and_epoch_bound_grant(self):
        self.observe()
        with patch.object(live, 'available', return_value=True), patch.object(gateway, 'submit') as send:
            row = self.approve_live()
            with self.settings(OPSHUB_HEALING_POLICY=json.dumps({'docker': {'api': {**RULE, 'cooldown_minutes': 60}}})):
                with self.assertRaises(WorkflowConflict):
                    live.dispatch(self.owner, self.plan.pk, row.revision)
            DockerMetric.objects.filter(pk=self.metric.pk).update(raw_stats={})
            with self.assertRaises(WorkflowConflict):
                live.dispatch(self.owner, self.plan.pk, row.revision)
            row.refresh_from_db()
            self.assertIsNone(row.claimed_at)
            send.assert_not_called()

    def test_unknown_opens_global_breaker_and_no_retry(self):
        self.observe()
        with patch.object(live, 'available', return_value=True), patch.object(gateway, 'submit', return_value='unknown') as send:
            row = self.approve_live()
            live.dispatch(self.owner, self.plan.pk, row.revision)
            self.assertEqual(self.result()['reason'], 'circuit_open_unresolved_claim')
            send.assert_called_once()

    def test_exited_without_healthcheck_uses_collector_unknown_marker(self):
        self.incident.fingerprint = incident_fingerprint('docker', 'api', 'container_not_running')
        self.job.result['review_scope'] = incident_scope(self.incident)
        DockerMetric.objects.filter(pk=self.metric.pk).update(status='exited', raw_stats={
            'recovery_inspect': {**self.observation, 'status': 'exited', 'running': False, 'health': None},
            'health_status': 'unknown'})
        self.assertEqual(self.result()['decision'], 'review_required')

    def test_budget_cooldown_and_permanent_fence(self):
        self.observe()
        with patch.object(live, 'available', return_value=True), patch.object(gateway, 'submit', return_value='acknowledged') as send:
            row = self.approve_live()
            receipt = live.dispatch(self.owner, self.plan.pk, row.revision)
            with self.settings(OPSHUB_HEALING_POLICY=json.dumps({'docker': {'api': {**RULE, 'daily_budget': 1}}})):
                self.assertEqual(self.result()['reason'], 'action_budget_exhausted')
            self.assertEqual(self.result()['reason'], 'target_cooldown')
            type(receipt).objects.filter(pk=receipt.pk).update(claimed_at=timezone.now()-timedelta(hours=2))
            self.assertEqual(self.result()['reason'], 'permanent_target_fence')
            type(self.plan).objects.filter(pk=self.plan.pk).update(state='verification_failed')
            self.assertEqual(self.result()['reason'], 'circuit_open_failures')
            send.assert_called_once()

    def test_assessment_page_requires_permission(self):
        policy.sweep()
        client = Client()
        client.force_login(self.reviewer)
        url = reverse('dashboard:healing_assessments')
        self.assertEqual(client.get(url).status_code, 403)
        self.reviewer.user_permissions.add(Permission.objects.get(codename='view_healing_policy'))
        self.assertContains(client.get(url), 'review_required')
        self.assertEqual(client.post(url).status_code, 405)
