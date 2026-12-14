import os
import uuid
from datetime import timedelta
from unittest.mock import patch

from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .diagnostic_jobs import process_one
from .models import DiagnosticJob
from .tasks import dispatch_diagnostics, run_diagnostic, recover_expired, MAX_ATTEMPTS


@override_settings(OPSHUB_DJANGO_UI_ENABLED=True, OPSHUB_DIAGNOSTIC_BACKEND='celery')
class CeleryDiagnosticTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': '', 'OPSHUB_DISABLE_LAYA': '1'})
        env.start()
        self.addCleanup(env.stop)
        self.operator = get_user_model().objects.create_user('celery-operator', is_staff=True)
        self.operator.user_permissions.add(Permission.objects.get(
            content_type__app_label='dashboard', codename='add_diagnosticjob'))
        self.client.force_login(self.operator)

    def job(self, **kwargs):
        return DiagnosticJob.objects.create(owner=self.operator, question='Check service', **kwargs)

    def reserve(self, job):
        with patch('apps.dashboard.tasks.run_diagnostic.apply_async') as publish:
            dispatch_diagnostics.run()
            publish.assert_called_once()
            args = publish.call_args.kwargs['args']
            self.assertEqual(args[0], job.pk)
            self.assertEqual(len(args), 2)
        job.refresh_from_db()
        return str(job.dispatch_token)

    def test_submit_persists_without_broker_access(self):
        with patch('apps.dashboard.tasks.run_diagnostic.apply_async') as publish:
            response = self.client.post(reverse('dashboard:ai_lab'), {'question': 'Analyze'})
        self.assertEqual(response.status_code, 302)
        publish.assert_not_called()
        self.assertEqual(DiagnosticJob.objects.get().status, 'queued')

    def test_dispatch_reserves_and_suppresses_duplicate_publications(self):
        job = self.job()
        token = self.reserve(job)
        with patch('apps.dashboard.tasks.run_diagnostic.apply_async') as publish:
            dispatch_diagnostics.run()
            publish.assert_not_called()
        self.assertEqual(str(job.dispatch_token), token)

    def test_lost_publication_recovered_and_old_token_rejected(self):
        job = self.job()
        with patch('apps.dashboard.tasks.run_diagnostic.apply_async', side_effect=ConnectionError):
            dispatch_diagnostics.run()
        job.refresh_from_db()
        old_token = str(job.dispatch_token)
        self.assertEqual(job.status, 'queued')
        DiagnosticJob.objects.filter(pk=job.pk).update(dispatch_after=timezone.now() - timedelta(seconds=1))
        token = self.reserve(job)
        self.assertNotEqual(old_token, token)
        with patch('apps.dashboard.diagnostic_jobs.diagnose', return_value={'engine_status': 'ok'}) as diagnose:
            run_diagnostic.run(job.pk, old_token)
            diagnose.assert_not_called()
            run_diagnostic.run(job.pk, token)
            run_diagnostic.run(job.pk, token)
            diagnose.assert_called_once()
            self.assertFalse(diagnose.call_args.kwargs['allow_remediation'])
        job.refresh_from_db()
        self.assertEqual(job.status, 'complete')
        self.assertEqual(job.attempts, 1)

    def test_transient_timeout_retries_with_backoff_and_fresh_token(self):
        job = self.job()
        token = self.reserve(job)
        with patch('apps.dashboard.tasks.diagnose_job', side_effect=SoftTimeLimitExceeded):
            run_diagnostic.run(job.pk, token)
        job.refresh_from_db()
        self.assertEqual(job.status, 'queued')
        self.assertEqual(job.attempts, 1)
        self.assertIsNone(job.dispatch_token)
        self.assertGreater(job.dispatch_after, timezone.now())
        with patch('apps.dashboard.tasks.run_diagnostic.apply_async') as publish:
            dispatch_diagnostics.run()
            publish.assert_not_called()
        DiagnosticJob.objects.filter(pk=job.pk).update(dispatch_after=timezone.now() - timedelta(seconds=1))
        second = self.reserve(job)
        with patch('apps.dashboard.tasks.diagnose_job', return_value={'summary': 'done'}):
            run_diagnostic.run(job.pk, second)
        job.refresh_from_db()
        self.assertEqual(job.status, 'complete')
        self.assertEqual(job.attempts, 2)

    def test_expired_lease_recovery_and_retry_exhaustion(self):
        now = timezone.now()
        job = self.job(status='running', attempts=1, dispatch_token=uuid.uuid4(), lease_expires_at=now - timedelta(seconds=1))
        self.assertEqual(recover_expired(now), (1, 0))
        job.refresh_from_db()
        self.assertEqual(job.status, 'queued')
        self.assertIsNone(job.dispatch_token)
        DiagnosticJob.objects.filter(pk=job.pk).update(status='running', attempts=MAX_ATTEMPTS,
            dispatch_token=uuid.uuid4(), lease_expires_at=now - timedelta(seconds=1))
        self.assertEqual(recover_expired(now), (0, 1))
        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')
        self.assertIsNotNone(job.finished_at)

    def test_stale_worker_cannot_overwrite_recovered_attempt(self):
        job = self.job()
        token = self.reserve(job)

        def recovered_while_running(_):
            DiagnosticJob.objects.filter(pk=job.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
            recover_expired(timezone.now())
            DiagnosticJob.objects.filter(pk=job.pk).update(status='complete', result={'summary': 'new report'})
            return {'summary': 'old report'}

        with patch('apps.dashboard.tasks.diagnose_job', side_effect=recovered_while_running):
            run_diagnostic.run(job.pk, token)
        job.refresh_from_db()
        self.assertEqual(job.result, {'summary': 'new report'})

    def test_permanent_failure_is_sanitized(self):
        job = self.job()
        token = self.reserve(job)
        with patch('apps.dashboard.tasks.diagnose_job', side_effect=ValueError('private token')):
            run_diagnostic.run(job.pk, token)
        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')
        self.assertNotIn('private token', str(job.result))

    def test_revoked_permission_never_invokes_engine(self):
        job = self.job()
        token = self.reserve(job)
        self.operator.user_permissions.clear()
        with patch('apps.dashboard.diagnostic_jobs.diagnose') as diagnose:
            run_diagnostic.run(job.pk, token)
            diagnose.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')

    def test_mode_and_workspace_guards(self):
        job = self.job()
        with patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': 'workspace'}):
            with patch('apps.dashboard.tasks.run_diagnostic.apply_async') as publish:
                dispatch_diagnostics.run()
                publish.assert_not_called()
        self.assertFalse(process_one())
        with self.assertRaises(CommandError):
            call_command('run_diagnostics_worker', once=True)
        with override_settings(OPSHUB_DIAGNOSTIC_BACKEND='local'):
            with patch('apps.dashboard.tasks.run_diagnostic.apply_async') as publish:
                dispatch_diagnostics.run()
                publish.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, 'queued')

    def test_live_and_legacy_running_rows_not_reclaimed(self):
        job = self.job(status='running', lease_expires_at=timezone.now() + timedelta(seconds=60))
        self.assertEqual(recover_expired(timezone.now()), (0, 0))
        DiagnosticJob.objects.filter(pk=job.pk).update(lease_expires_at=None)
        self.assertEqual(recover_expired(timezone.now()), (0, 0))
        job.refresh_from_db()
        self.assertEqual(job.status, 'running')
