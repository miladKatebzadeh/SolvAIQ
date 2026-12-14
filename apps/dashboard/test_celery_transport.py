"""Opt-in integration test: actual Redis transport, Celery worker, SQL state."""
import os
import time
from unittest import skipUnless
from unittest.mock import patch

from celery.contrib.testing.worker import start_worker
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import OperationalError
from django.test import TransactionTestCase, override_settings

from config.celery import app
from .models import DiagnosticJob
from .tasks import dispatch_diagnostics


@skipUnless(os.getenv('OPSHUB_TEST_REDIS') == '1', 'Requires isolated test Redis')
@override_settings(OPSHUB_DJANGO_UI_ENABLED=True, OPSHUB_DIAGNOSTIC_BACKEND='celery')
class RedisTransportTests(TransactionTestCase):
    def test_real_dispatch_and_consumption(self):
        operator = get_user_model().objects.create_user('redis-worker-test', is_staff=True)
        operator.user_permissions.add(Permission.objects.get(content_type__app_label='dashboard',
            codename='add_diagnosticjob'))
        job = DiagnosticJob.objects.create(owner=operator, question='Analyze test')
        with patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': '', 'OPSHUB_DISABLE_LAYA': '1'}):
            with patch('apps.dashboard.diagnostic_jobs.diagnose', return_value={'engine_status': 'ok',
                    'user_report': {'summary': 'Redis transport succeeded'}}) as diagnose:
                with start_worker(app, pool='solo', concurrency=1, perform_ping_check=False,
                        queues=['opshub.maintenance', 'opshub.diagnostics'], shutdown_timeout=20):
                    dispatch_diagnostics.apply_async()
                    deadline = time.monotonic() + 20
                    while time.monotonic() < deadline:
                        try:
                            job.refresh_from_db()
                        except OperationalError:
                            time.sleep(0.1)
                            continue
                        if job.status in ('complete', 'failed'):
                            break
                        time.sleep(0.1)
                    self.assertEqual(job.status, 'complete', job.result)
                    self.assertEqual(job.result['summary'], 'Redis transport succeeded')
                    self.assertEqual(job.attempts, 1)
                    diagnose.assert_called_once()
                    self.assertFalse(diagnose.call_args.kwargs['allow_remediation'])
