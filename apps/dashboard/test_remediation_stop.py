from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from .models import RemediationDispatch, RemediationStopControl
from .test_remediation_dispatch import CONFIG, LiveFixture
from . import remediation_dispatch as live, remediation_gateway as gateway, remediation_stop as stop
from .workflow import WorkflowConflict


@override_settings(**CONFIG)
class StopTests(LiveFixture, TestCase):
    def setUp(self):
        super().setUp()
        users = get_user_model().objects
        self.stopper = users.create_user('emergency-stopper', is_staff=True)
        self.resumer = users.create_user('emergency-resumer', is_staff=True)
        self.stopper.user_permissions.add(*Permission.objects.filter(
            content_type__app_label='dashboard',
            codename__in=['stop_remediation', 'resume_remediation']))
        self.resumer.user_permissions.add(Permission.objects.get(
            content_type__app_label='dashboard', codename='resume_remediation'))

    def stop_now(self):
        return stop.change(self.stopper, 'stop', '', 'Emergency review')

    def request_resume(self):
        return stop.change(self.stopper, 'request_resume', str(stop.current().epoch), 'Request review')

    def resume(self, request):
        return stop.change(self.resumer, 'resume', str(request.epoch), 'Independent approval')

    def test_stopped_blocks_grant_and_missing_row_fails_closed(self):
        self.observe()
        with patch.object(live, 'available', return_value=True), patch.object(gateway, 'submit') as send:
            view = live.panel(self.plan, self.reviewer)
            self.stop_now()
            self.assertIsNone(live.panel(self.plan, self.reviewer))
            with self.assertRaises(WorkflowConflict):
                live.grant(self.reviewer, self.plan.pk, view['revision'])
            RemediationStopControl.objects.all().delete()
            self.assertIsNone(stop.active_epoch())
            with self.assertRaises(WorkflowConflict):
                live.grant(self.reviewer, self.plan.pk, view['revision'])
            send.assert_not_called()

    def test_stop_revokes_unused_grant_and_resume_does_not_reactivate(self):
        self.observe()
        with patch.object(live, 'available', return_value=True), patch.object(gateway, 'submit') as send:
            row = self.approve_live()
            old_epoch = stop.active_epoch()
            self.stop_now()
            row.refresh_from_db()
            self.assertEqual(row.status, 'revoked')
            self.assertIsNone(row.claimed_at)
            with self.assertRaises(WorkflowConflict):
                live.dispatch(self.owner, self.plan.pk, row.revision)
            request = self.request_resume()
            resumed = self.resume(request)
            self.assertNotEqual(str(resumed.epoch), old_epoch)
            with self.assertRaises(WorkflowConflict):
                live.dispatch(self.owner, self.plan.pk, row.revision)
            send.assert_not_called()

    def test_two_person_resume_and_stale_request(self):
        self.stop_now()
        request = self.request_resume()
        self.assertIsNone(stop.active_epoch())
        with self.assertRaises(PermissionDenied):
            stop.change(self.stopper, 'resume', str(request.epoch), 'Self approval')
        with self.assertRaises(WorkflowConflict):
            stop.change(self.resumer, 'resume', 'stale', 'Stale approval')
        self.stop_now()
        with self.assertRaises(WorkflowConflict):
            self.resume(request)
        request = self.request_resume()
        self.resume(request)
        self.assertIsNotNone(stop.active_epoch())
        self.assertEqual(AuditEvent.objects.filter(resource_type='remediation_stop').count(), 5)

    def test_revoked_requester_cannot_be_resumed(self):
        self.stop_now()
        request = self.request_resume()
        self.stopper.user_permissions.remove(Permission.objects.get(
            content_type__app_label='dashboard', codename='stop_remediation'))
        with self.assertRaises(PermissionDenied):
            self.resume(request)
        self.assertIsNone(stop.active_epoch())

    def test_stop_after_claim_before_network_preserves_fence(self):
        self.observe()
        real_epoch = stop.active_epoch
        with patch.object(live, 'available', return_value=True):
            row = self.approve_live()

            def check_epoch(*, lock=False):
                if not lock and RemediationDispatch.objects.filter(pk=row.pk, status='claimed').exists():
                    self.stop_now()
                return real_epoch(lock=lock)

            with patch.object(stop, 'active_epoch', side_effect=check_epoch), patch.object(gateway, 'submit') as send:
                receipt = live.dispatch(self.owner, self.plan.pk, row.revision)
                send.assert_not_called()
            self.assertEqual(receipt.status, 'unknown')
            self.assertTrue(live._fenced({'resource': 'api', 'container_id': 'a'*64}))

    def test_stop_csrf_permissions_and_disabled_workflow(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.stopper)
        url = reverse('dashboard:emergency_stop')
        self.assertEqual(client.get(url).status_code, 405)
        status = reverse('dashboard:stop_status')
        self.assertEqual(client.get(status).status_code, 200)
        data = {'action': 'stop', 'confirm': 'stop', 'note': 'Emergency'}
        self.assertEqual(client.post(url, data).status_code, 403)
        data['csrfmiddlewaretoken'] = client.cookies['csrftoken'].value
        with self.settings(OPSHUB_CONTROLLED_WORKFLOW_ENABLED=False, OPSHUB_REMEDIATION_EXECUTION_ENABLED=False):
            self.assertEqual(client.post(url, data).status_code, 302)
        self.assertIsNone(stop.active_epoch())
        with self.assertRaises(PermissionDenied):
            stop.change(self.owner, 'stop', '', 'Unauthorized')

    def test_expired_resume_requires_fresh_request(self):
        self.stop_now()
        request = self.request_resume()
        RemediationStopControl.objects.filter(pk=1).update(
            resume_requested_at=timezone.now() - timedelta(minutes=5))
        with self.assertRaises(WorkflowConflict):
            self.resume(request)
        self.assertIsNone(stop.active_epoch())
        replacement = self.request_resume()
        self.assertNotEqual(replacement.epoch, request.epoch)
        self.resume(replacement)
        self.assertIsNotNone(stop.active_epoch())

    @override_settings(OPSHUB_REMEDIATION_STOP_READ_TOKEN='separate-test-read-token-123456789')
    def test_private_stop_state_auth_and_disabled_execution(self):
        client = Client()
        url = '/api/remediation/stop-state/'
        self.assertEqual(client.get(url).status_code, 403)
        self.assertEqual(client.get(url, HTTP_AUTHORIZATION='Bearer invalid').status_code, 403)
        with self.settings(OPSHUB_REMEDIATION_EXECUTION_ENABLED=False):
            response = client.get(url, HTTP_AUTHORIZATION='Bearer separate-test-read-token-123456789')
        self.assertEqual(response.status_code, 503)
        self.assertIsNone(response.json()['epoch'])
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(client.post(url).status_code, 405)
