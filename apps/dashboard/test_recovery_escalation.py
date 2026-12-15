from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from .models import RecoveryCheck, RecoveryEscalation
from .test_remediation_dispatch import CONFIG, LiveFixture
from . import remediation_dispatch as live, remediation_gateway as gateway
from .recovery_escalation import acknowledge, sweep, CLAIM_GRACE
from .workflow import WorkflowConflict


@override_settings(**CONFIG)
class EscalationTests(LiveFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.verifier = get_user_model().objects.create_user('escalation-verifier', is_staff=True)
        self.verifier.user_permissions.add(*Permission.objects.filter(codename__in=[
            'verify_remediationplan', 'review_recoveryescalation']))

    def submit(self, outcome='unknown'):
        with patch.object(live, 'available', return_value=True):
            self.observe()
            row = self.approve_live()
            with patch.object(gateway, 'submit', return_value=outcome):
                self.dispatch = live.dispatch(self.owner, self.plan.pk, row.revision)
        self.plan.refresh_from_db()

    def test_unknown_escalates_once_and_ack_does_not_release_fence(self):
        self.submit()
        with self.settings(OPSHUB_REMEDIATION_EXECUTION_ENABLED=False,
                           OPSHUB_RECOVERY_VERIFICATION_ENABLED=False):
            with patch.object(gateway, 'submit') as transport:
                self.assertEqual(sweep(), 1)
                self.assertEqual(sweep(), 0)
                row = RecoveryEscalation.objects.get()
                self.assertEqual(row.reason, 'unknown_outcome')
                self.assertFalse(row.snapshot['execution_authorized'])
                self.assertFalse(row.snapshot['rollback_supported'])
                with self.assertRaises(PermissionDenied):
                    acknowledge(self.owner, self.plan.pk, row.revision, 'Not allowed')
                with self.assertRaises(PermissionDenied):
                    acknowledge(self.reviewer, self.plan.pk, row.revision, 'Not allowed')
                with self.assertRaises(WorkflowConflict):
                    acknowledge(self.verifier, self.plan.pk, 'b'*64, 'Stale')
                acknowledge(self.verifier, self.plan.pk, row.revision, 'Investigate manually')
                with self.assertRaises(WorkflowConflict):
                    acknowledge(self.verifier, self.plan.pk, row.revision, 'Duplicate')
                transport.assert_not_called()
        row.refresh_from_db()
        self.assertEqual(row.reviewed_by, self.verifier)
        self.assertEqual(row.review_note, 'Investigate manually')
        self.assertTrue(live._fenced({'resource': 'api', 'container_id': 'a'*64}))
        self.dispatch.refresh_from_db()
        self.plan.refresh_from_db()
        self.assertEqual(self.dispatch.status, 'unknown')
        self.assertEqual(self.plan.state, 'manual')
        self.assertEqual(AuditEvent.objects.filter(resource_type='recovery_escalation').count(), 2)

    def test_acknowledged_waits_for_terminal_recovery(self):
        self.submit('acknowledged')
        self.assertEqual(sweep(), 0)
        check = RecoveryCheck.objects.get(plan=self.plan)
        for status in ('unhealthy', 'unknown', 'recovered'):
            RecoveryCheck.objects.filter(pk=check.pk).update(status=status)
            self.assertEqual(sweep(), 0)
        RecoveryCheck.objects.filter(pk=check.pk).update(status='expired')
        self.assertEqual(sweep(), 1)
        self.assertEqual(RecoveryEscalation.objects.get().reason, 'recovery_expired')

    def test_missing_check_and_cancelled_cases(self):
        self.submit('acknowledged')
        RecoveryCheck.objects.filter(plan=self.plan).delete()
        self.assertEqual(sweep(), 1)
        self.assertEqual(RecoveryEscalation.objects.get().reason, 'missing_recovery_check')

    def test_cancelled_after_claim(self):
        self.submit('acknowledged')
        type(self.plan).objects.filter(pk=self.plan.pk).update(state='cancelled')
        self.assertEqual(sweep(), 1)
        self.assertEqual(RecoveryEscalation.objects.get().reason, 'cancelled_after_claim')

    def test_crash_claim_grace_no_retry(self):
        self.submit()
        type(self.dispatch).objects.filter(pk=self.dispatch.pk).update(status='claimed', finished_at=None)
        with patch('django.utils.timezone.now', return_value=self.dispatch.expires_at + CLAIM_GRACE - timedelta(seconds=1)):
            self.assertEqual(sweep(), 0)
        with patch('django.utils.timezone.now', return_value=self.dispatch.expires_at + CLAIM_GRACE):
            self.assertEqual(sweep(), 1)
        self.assertEqual(RecoveryEscalation.objects.get().reason, 'unresolved_claim')

    def test_revoked_permission_checked_on_post(self):
        self.submit()
        sweep()
        row = RecoveryEscalation.objects.get()
        self.assertTrue(self.verifier.has_perm('dashboard.review_recoveryescalation'))
        self.verifier.user_permissions.remove(Permission.objects.get(codename='review_recoveryescalation'))
        with self.assertRaises(PermissionDenied):
            acknowledge(self.verifier, self.plan.pk, row.revision, 'Revoked')

    def test_ui_post_confirmation_and_csrf(self):
        self.submit()
        sweep()
        row = RecoveryEscalation.objects.get()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.verifier)
        url = reverse('dashboard:plan_escalation', args=[self.plan.pk])
        self.assertEqual(client.get(url).status_code, 405)
        self.assertContains(client.get(reverse('dashboard:plan_detail', args=[self.plan.pk])), 'Controlled failure handoff')
        data = {'revision': row.revision, 'note': 'Investigate', 'confirm': 'acknowledge'}
        self.assertEqual(client.post(url, data).status_code, 403)
        data['csrfmiddlewaretoken'] = client.cookies['csrftoken'].value
        self.assertEqual(client.post(url, {**data, 'confirm': 'yes'}).status_code, 400)
        self.assertEqual(client.post(url, data).status_code, 302)
        row.refresh_from_db()
        self.assertIsNotNone(row.reviewed_at)
