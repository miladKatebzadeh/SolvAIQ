from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, override_settings, Client
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.mcp.models import SystemSetting, set_setting
from .models import RemediationStopControl, RecoveryEscalation
from .test_remediation_dispatch import CONFIG, LiveFixture
from . import controlled_rollback as config, compensation
from . import remediation_dispatch as live, remediation_gateway as gateway
from . import recovery_escalation as escalation
from .workflow import WorkflowConflict


def user(name, *permissions):
    actor = get_user_model().objects.create_user(name, is_staff=True)
    for qualified in permissions:
        app, code = qualified.split('.')
        actor.user_permissions.add(Permission.objects.get(content_type__app_label=app, codename=code))
    return actor


@override_settings(**{**CONFIG, 'OPSHUB_CONFIG_ROLLBACK_ENABLED': True,
                      'OPSHUB_CONFIG_ROLLBACK_ENVIRONMENT': 'staging'})
class ConfigRollbackTests(TestCase):
    def setUp(self):
        RemediationStopControl.objects.update_or_create(pk=1, defaults={'stopped': False, 'resume_requested_by': None})
        self.setting = SystemSetting.objects.create(key='tool_timeout', value='60')
        self.owner = user('config-owner', 'dashboard.run_configrollback', 'mcp.change_systemsetting')
        self.reviewer = user('config-reviewer', 'dashboard.review_configrollback')
        self.verifier = user('config-verifier', 'dashboard.verify_configrollback')
        self.gate = patch.object(config, 'available', return_value=True)
        self.gate.start()
        self.addCleanup(self.gate.stop)

    def proposed(self):
        return config.propose(self.owner, '60', self.setting.revision, '90')

    def apply(self):
        row = self.proposed()
        row = config.advance(self.reviewer, row.pk, 'approve', row.revision)
        return config.advance(self.owner, row.pk, 'apply', row.revision)

    def restore_grant(self, row):
        row = config.advance(self.owner, row.pk, 'request_restore', row.revision)
        return config.advance(self.reviewer, row.pk, 'approve_restore', row.revision)

    def test_historical_settings_schema_does_not_include_future_revision(self):
        executor = MigrationExecutor(connection)
        state = executor.loader.project_state([('mcp', '0002_systemsetting')])
        historical = state.apps.get_model('mcp', 'SystemSetting')
        self.assertEqual({field.name for field in historical._meta.local_fields},
                         {'id', 'key', 'value'})
        from importlib import import_module
        migration = import_module('apps.mcp.migrations.0002_systemsetting')
        # Exercise the legacy missing-table branch using the historical state;
        # creating an actual second settings table would interfere with tests.
        from unittest.mock import MagicMock
        editor = MagicMock()
        editor.connection.introspection.table_names.return_value = []
        migration.forwards(state.apps, editor)
        editor.create_model.assert_called_once_with(historical)
        with connection.cursor() as cursor:
            columns = connection.introspection.get_table_description(cursor, 'mcp_systemsetting')
        self.assertEqual(sum(col.name == 'revision' for col in columns), 1)

    def test_forward_restore_and_independent_readback(self):
        row = self.apply()
        self.setting.refresh_from_db()
        self.assertEqual((self.setting.value, self.setting.revision), ('90', 1))
        row = self.restore_grant(row)
        old_revision = row.revision
        row = config.advance(self.owner, row.pk, 'restore', row.revision)
        self.setting.refresh_from_db()
        self.assertEqual((self.setting.value, self.setting.revision), ('60', 2))
        with self.assertRaises(WorkflowConflict):
            config.advance(self.owner, row.pk, 'restore', old_revision)
        with self.assertRaises(PermissionDenied):
            config.advance(self.reviewer, row.pk, 'verify', row.revision)
        RemediationStopControl.objects.filter(pk=1).update(stopped=True)
        row = config.advance(self.verifier, row.pk, 'verify', row.revision)
        self.assertEqual(row.state, 'verified')
        self.assertEqual(AuditEvent.objects.filter(resource_type='controlled_config_change').count(), 7)

    def test_drift_and_stopped_restore_are_denied(self):
        row = self.restore_grant(self.apply())
        RemediationStopControl.objects.filter(pk=1).update(stopped=True)
        with self.assertRaises(WorkflowConflict):
            config.advance(self.owner, row.pk, 'restore', row.revision)
        RemediationStopControl.objects.filter(pk=1).update(stopped=False)
        SystemSetting.objects.filter(pk=self.setting.pk).update(value='120', revision=2)
        with self.assertRaises(WorkflowConflict):
            config.advance(self.owner, row.pk, 'restore', row.revision)
        self.setting.refresh_from_db()
        self.assertEqual(self.setting.value, '120')

    def test_stale_approval_revocation_and_expiry(self):
        row = self.proposed()
        with self.assertRaises(PermissionDenied):
            config.advance(self.owner, row.pk, 'approve', row.revision)
        with self.assertRaises(WorkflowConflict):
            config.advance(self.reviewer, row.pk, 'approve', 'a'*64)
        with patch('django.utils.timezone.now', return_value=row.expires_at):
            with self.assertRaises(WorkflowConflict):
                config.advance(self.reviewer, row.pk, 'approve', row.revision)
        row = config.advance(self.reviewer, row.pk, 'approve', row.revision)
        self.reviewer.user_permissions.clear()
        with self.assertRaises(PermissionDenied):
            config.advance(self.owner, row.pk, 'apply', row.revision)
        self.setting.refresh_from_db()
        self.assertEqual(self.setting.value, '60')

    def test_invalid_values_and_http_confirmation(self):
        for bad in ('0', '181', 'https://example.test', '060'):
            with self.assertRaises(WorkflowConflict):
                config.propose(self.owner, '60', 0, bad)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        url = reverse('dashboard:config_rollback')
        self.assertContains(client.get(url), 'Controlled configuration rollback')
        data = {'action': 'propose', 'before': '60', 'version': '0', 'after': '90', 'confirm': 'config_only'}
        self.assertEqual(client.post(url, data).status_code, 403)
        data['csrfmiddlewaretoken'] = client.cookies['csrftoken'].value
        self.assertEqual(client.post(url, {**data, 'confirm': 'no'}).status_code, 400)
        self.assertEqual(client.post(url, data).status_code, 302)
        self.setting.refresh_from_db()
        self.assertEqual(self.setting.value, '60')

    @skipUnless(connection.vendor == 'postgresql', 'Revision trigger is PostgreSQL only')
    def test_aba_write_via_existing_settings_service_invalidates_restore(self):
        row = self.restore_grant(self.apply())
        set_setting('tool_timeout', '120')
        set_setting('tool_timeout', '90')
        self.setting.refresh_from_db()
        self.assertEqual(self.setting.revision, 3)
        with self.assertRaises(WorkflowConflict):
            config.advance(self.owner, row.pk, 'restore', row.revision)
        self.assertEqual(self.setting.value, '90')


@override_settings(**CONFIG)
class CompensationTests(LiveFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.owner.user_permissions.add(Permission.objects.get(content_type__app_label='dashboard', codename='add_compensationcase'))
        self.approver = user('compensation-approver', 'dashboard.verify_remediationplan',
            'dashboard.review_recoveryescalation', 'dashboard.review_compensationcase')
        self.verifier = user('compensation-verifier', 'dashboard.verify_remediationplan',
            'dashboard.verify_compensationcase')
        with patch.object(live, 'available', return_value=True):
            self.observe()
            row = self.approve_live()
            with patch.object(gateway, 'submit', return_value='unknown'):
                self.dispatch = live.dispatch(self.owner, self.plan.pk, row.revision)
        escalation.sweep()
        self.handoff = RecoveryEscalation.objects.get(dispatch=self.dispatch)
        escalation.acknowledge(self.approver, self.plan.pk, self.handoff.revision, 'Investigate independently')

    def test_manual_compensation_never_claims_rollback_or_releases_fence(self):
        with patch.object(gateway, 'submit') as send:
            row = compensation.propose(self.owner, self.plan.pk, self.handoff.revision, 'External recovery ticket')
            with self.assertRaises(PermissionDenied):
                compensation.advance(self.owner, self.plan.pk, 'approve', row.revision, 'Self approval')
            row = compensation.advance(self.approver, self.plan.pk, 'approve', row.revision, 'Review evidence only')
            row = compensation.advance(self.owner, self.plan.pk, 'report', row.revision, 'External evidence reference')
            with self.assertRaises(PermissionDenied):
                compensation.advance(self.approver, self.plan.pk, 'review', row.revision, 'Not independent')
            row = compensation.advance(self.verifier, self.plan.pk, 'review', row.revision, 'Evidence reviewed, not verified rollback')
            send.assert_not_called()
        self.assertEqual(row.state, 'manual_reviewed')
        self.assertTrue(live._fenced({'resource': 'api', 'container_id': 'a'*64}))
        self.dispatch.refresh_from_db()
        self.assertEqual(self.dispatch.status, 'unknown')
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.state, 'manual')

    def test_stale_and_duplicate_compensation_denied(self):
        row = compensation.propose(self.owner, self.plan.pk, self.handoff.revision, 'Evidence')
        with self.assertRaises(WorkflowConflict):
            compensation.propose(self.owner, self.plan.pk, self.handoff.revision, 'Duplicate')
        with self.assertRaises(WorkflowConflict):
            compensation.advance(self.approver, self.plan.pk, 'approve', 'a'*64, 'Stale')
        with patch('django.utils.timezone.now', return_value=row.expires_at):
            with self.assertRaises(WorkflowConflict):
                compensation.advance(self.approver, self.plan.pk, 'approve', row.revision, 'Expired')
