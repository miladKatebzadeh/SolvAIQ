from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase, SimpleTestCase, override_settings
from django.utils import timezone

from apps.collector.models import DockerMetric
from apps.collector.docker_recovery import projection
from .models import RecoveryCheck
from .test_remediation_dispatch import CONFIG, LiveFixture
from .test_remediation_preflight import payload
from . import remediation_dispatch as live, remediation_gateway as gateway
from .workflow import WorkflowConflict, transition, verify_due, actions_for


class ProjectionTests(SimpleTestCase):
    def test_only_successful_exact_inspect_projects(self):
        raw = payload()
        raw['State']['OOMKilled'] = False
        now = timezone.now()
        evidence = projection(raw, 'a'*64, 'api', now)
        self.assertEqual(evidence['container_id'], 'a'*64)
        self.assertNotIn('PRIVATE', str(evidence))
        self.assertIsNone(projection(raw, 'b'*64, 'api', now))
        self.assertIsNone(projection(raw, 'a'*64, 'other', now))
        raw['State']['OOMKilled'] = None
        self.assertIsNone(projection(raw, 'a'*64, 'api', now))


@override_settings(**CONFIG)
class LiveRecoveryTests(LiveFixture, TestCase):
    def setUp(self):
        super().setUp()
        # A distinct verification actor avoids reusing a user with cached permissions.
        self.verifier = get_user_model().objects.create_user('live-recovery-verifier', is_staff=True)
        self.verifier.user_permissions.add(Permission.objects.get(codename='verify_remediationplan'))
        # Test the recovery workflow on SQLite too. Actual live claims remain
        # PostgreSQL-only; this fixture mocks the availability gate and transport.
        with patch.object(live, 'available', return_value=True):
            self.observe()
            row = self.approve_live()
            with patch.object(gateway, 'submit', return_value='acknowledged'):
                self.dispatch = live.dispatch(self.owner, self.plan.pk, row.revision)
        self.plan.refresh_from_db()
        self.check = RecoveryCheck.objects.get(plan=self.plan)
        self.start = self.check.report.created_at
        self.incident.status = 'resolved'
        self.incident.resolved_at = self.start
        self.incident.save()
        self.lifetime = self.start + timedelta(seconds=1)

    def at(self, seconds):
        return self.start + timedelta(seconds=seconds)

    def tick(self, seconds):
        with patch('django.utils.timezone.now', return_value=self.at(seconds)):
            self.assertEqual(verify_due(), 1)
        self.check.refresh_from_db()
        return self.check.status

    def sample(self, seconds, **changes):
        raw = payload()
        raw['State'].update(OOMKilled=False, Health={'Status': 'healthy'},
            StartedAt=self.lifetime.isoformat().replace('+00:00', 'Z'))
        obs = projection(raw, 'a'*64, 'api', self.at(seconds))
        obs.update(changes)
        DockerMetric.objects.update_or_create(container_name='api', defaults={
            'timestamp': self.at(seconds), 'status': 'running', 'restart_count': 2,
            'raw_stats': {'health_status': 'healthy', 'recovery_inspect': obs}})
        return self.tick(seconds)

    def stable(self):
        self.assertEqual(self.sample(60), 'observing')
        self.assertEqual(self.sample(120), 'observing')
        self.assertEqual(self.sample(180), 'recovered')

    def test_auto_enrollment_and_independent_final_review(self):
        self.assertEqual(self.plan.state, 'verify')
        self.assertEqual(self.check.report.actor, 'system')
        self.assertEqual(self.check.status, 'pending')
        self.stable()
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.state, 'verify')
        with patch('django.utils.timezone.now', return_value=self.at(181)):
            self.assertNotIn('pass', dict(actions_for(self.plan, self.reviewer)))
            with self.assertRaises(PermissionDenied):
                transition(self.reviewer, self.plan.pk, action='pass', expected_state='verify',
                    expected_digest=self.plan.digest, note='Not a verifier')
            self.assertIn('pass', dict(actions_for(self.plan, self.verifier)))
            result = transition(self.verifier, self.plan.pk, action='pass', expected_state='verify',
                expected_digest=self.plan.digest, note='Independent review')
        self.assertEqual(result.state, 'verification_passed')

    def test_name_only_wrong_id_old_lifetime_and_health_rejected(self):
        DockerMetric.objects.create(container_name='api', timestamp=self.at(60),
            status='running', raw_stats={'health_status': 'healthy'})
        self.assertEqual(self.tick(60), 'unknown')
        self.assertEqual(self.sample(120, container_id='b'*64), 'unknown')
        self.assertEqual(self.sample(180, started_at='2026-01-01T00:00:00.123456789Z'), 'unknown')
        self.assertEqual(self.sample(240, health=None), 'unhealthy')
        self.assertEqual(self.sample(300, oom_killed=True), 'unhealthy')
        self.assertEqual(self.check.samples, [])

    def test_duplicate_stale_and_new_lifetime_reset(self):
        self.sample(60)
        self.assertEqual(self.tick(120), 'observing')
        self.assertEqual(len(self.check.samples), 1)
        self.assertEqual(self.tick(180), 'unknown')
        self.sample(240)
        self.sample(300)
        self.lifetime = self.at(310)
        self.assertEqual(self.sample(360), 'observing')
        self.assertEqual(len(self.check.samples), 1)

    def test_final_review_fails_if_evidence_stale_even_when_disabled(self):
        self.stable()
        with self.settings(OPSHUB_RECOVERY_VERIFICATION_ENABLED=False):
            with patch('django.utils.timezone.now', return_value=self.at(280)):
                with self.assertRaises(WorkflowConflict):
                    transition(self.verifier, self.plan.pk, action='pass', expected_state='verify',
                        expected_digest=self.plan.digest, note='Not enough evidence')
        self.check.refresh_from_db()
        self.assertEqual(self.check.status, 'unknown')

    def test_missing_check_cannot_bypass_live_gate(self):
        self.check.delete()
        self.plan.refresh_from_db()
        self.assertNotIn('pass', dict(actions_for(self.plan, self.verifier)))
        with self.assertRaises(WorkflowConflict):
            transition(self.verifier, self.plan.pk, action='pass', expected_state='verify',
                expected_digest=self.plan.digest, note='Missing evidence')
