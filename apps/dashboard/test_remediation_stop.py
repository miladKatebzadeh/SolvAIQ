from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings

from .models import RemediationStop
from .test_remediation_dispatch import CONFIG, LiveFixture
from . import remediation_dispatch as live, remediation_gateway as gateway, remediation_stop as stop
from .workflow import WorkflowConflict


@override_settings(**CONFIG)
class StopTests(LiveFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.a = get_user_model().objects.create_user('stop-a', is_staff=True)
        self.b = get_user_model().objects.create_user('stop-b', is_staff=True)
        self.a.user_permissions.add(*Permission.objects.filter(codename__in=['stop_remediation', 'resume_remediation']))
        self.b.user_permissions.add(Permission.objects.get(codename='resume_remediation'))

    def test_stop_resume_invalidates_existing_grant(self):
        with patch.object(live, 'available', return_value=True), patch.object(gateway, 'submit') as submit:
            self.observe()
            grant = self.approve_live()
            row = stop.change(self.a, 'stop', '', 'Stop now')
            self.assertIsNone(stop.epoch())
            with self.assertRaises(WorkflowConflict):
                live.dispatch(self.owner, self.plan.pk, grant.revision)
            row = stop.change(self.a, 'request_resume', str(row.epoch), 'Resume review')
            with self.assertRaises(WorkflowConflict):
                stop.change(self.a, 'approve_resume', str(row.epoch), 'Same actor')
            stop.change(self.b, 'approve_resume', str(row.epoch), 'Independent review')
            with self.assertRaises(WorkflowConflict):
                live.dispatch(self.owner, self.plan.pk, grant.revision)
            submit.assert_not_called()
        grant.refresh_from_db()
        self.assertIsNone(grant.claimed_at)

    def test_missing_state_and_unauthorized_stop(self):
        with self.assertRaises(PermissionDenied):
            stop.change(self.owner, 'stop', '', 'No permission')
        RemediationStop.objects.filter(pk=1).delete()
        self.assertIsNone(stop.epoch())
        with patch.object(live, 'available', return_value=True):
            self.observe()
            self.assertIsNone(live.panel(self.plan, self.reviewer))

    def test_stop_cancels_pending_resume(self):
        row = stop.change(self.a, 'stop', '', 'Stop')
        row = stop.change(self.a, 'request_resume', str(row.epoch), 'Review')
        old = str(row.epoch)
        stop.change(self.a, 'stop', '', 'Stop again')
        with self.assertRaises(WorkflowConflict):
            stop.change(self.b, 'approve_resume', old, 'Old request')
        self.assertIsNone(stop.epoch())
