import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.collector.models import DockerMetric, JenkinsBuild
from apps.incidents.models import Incident
from .isolated_checks import check
from .models import DiagnosticJob, IsolatedRun, RemediationPlan
from .workflow import WorkflowConflict, actions_for, expire_due, incident_scope, propose, transition


@skipUnless(sys.platform == 'linux', 'Linux worker')
@override_settings(OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True, OPSHUB_DJANGO_UI_ENABLED=True,
    OPSHUB_ISOLATED_CHECKS_ENABLED=True, OPSHUB_WORKFLOW_POLICY='{}')
class CheckTests(TransactionTestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': ''})
        env.start()
        self.addCleanup(env.stop)
        users = get_user_model().objects
        self.owner = users.create_user('owner', is_staff=True)
        self.owner.user_permissions.add(*Permission.objects.filter(codename__in=[
            'add_diagnosticjob', 'add_remediationplan', 'change_incident']))
        self.reviewer = users.create_user('reviewer', is_staff=True)
        self.reviewer.user_permissions.add(Permission.objects.get(codename='review_remediationplan'))
        now = timezone.now()
        self.incident = Incident.objects.create(fingerprint='checks', source='docker', resource='api',
            title='Stopped', first_seen=now, last_seen=now)
        self.job = DiagnosticJob.objects.create(owner=self.owner, incident=self.incident,
            question='Analyze', status='complete', finished_at=now, result={'engine_status': 'ok',
                'evidence': ['Container exited.'], 'review_scope': incident_scope(self.incident)})

    def submit(self, *kinds):
        return propose(self.owner, self.job.pk, steps='Check service', rollback='Stop',
            verification='Check status', actions=[dict(kind=k, evidence_index=0, rationale='Check',
                parameters={'window_minutes': 5} if k == 'observe_metrics' else {}) for k in kinds])

    def move(self, plan, action, actor=None):
        return transition(actor or self.owner, plan.pk, action=action,
            expected_digest=plan.digest, expected_state=plan.state, note='Check stored data')

    def grant(self, *kinds):
        return self.move(self.submit(*kinds), 'approve_checks', self.reviewer)

    def test_real_worker_scoped_steps_and_replay(self):
        now = timezone.now()
        for name, minutes, cpu in [('other', 0, 99), ('api', 10, 95), ('api', 0, 5)]:
            DockerMetric.objects.create(container_name=name, status='running',
                timestamp=now-timedelta(minutes=minutes), cpu_percent=cpu)
        plan = self.grant('review_evidence', 'inspect_container', 'observe_metrics')
        self.assertIn('run_checks', dict(actions_for(plan, self.owner)))
        self.move(plan, 'run_checks')
        run = IsolatedRun.objects.get()
        self.assertEqual(run.status, 'complete')
        self.assertEqual(run.results[0]['summary']['failure_terms'], 1)
        self.assertTrue(run.results[1]['summary']['running'])
        self.assertEqual(run.results[2]['summary']['peak_cpu_percent'], 5)
        with self.assertRaises(WorkflowConflict):
            self.move(plan, 'run_checks')
        self.assertEqual(self.move(plan, 'start').state, 'manual')

    def test_build_projection(self):
        JenkinsBuild.objects.create(job_name='test', build_number=4, updated_at=timezone.now(),
            result='FAILURE', console_output='private')
        result = check({'kind': 'review_build', 'target': {'resource': 'test'}})
        self.assertEqual(result['summary'], {'success': False, 'build': 4, 'duration_ms': 0})

    def test_manual_grant_cannot_execute(self):
        plan = self.move(self.submit('review_evidence'), 'approve', self.reviewer)
        with self.assertRaises(WorkflowConflict):
            self.move(plan, 'run_checks')

    def test_no_partial_grant(self):
        plan = self.submit('review_evidence', 'escalate')
        with self.assertRaises(WorkflowConflict):
            self.move(plan, 'approve_checks', self.reviewer)
        self.assertFalse(IsolatedRun.objects.exists())

    def test_missing_data_stops_remaining_steps(self):
        plan = self.grant('inspect_container', 'review_evidence')
        self.move(plan, 'run_checks')
        self.assertEqual(IsolatedRun.objects.get().results,
            [{'kind': 'inspect_container', 'status': 'no_data'}])

    def test_disabled_revoked_and_expired(self):
        plan = self.grant('review_evidence')
        with self.assertRaises(PermissionDenied):
            self.move(plan, 'run_checks', self.reviewer)
        with self.settings(OPSHUB_ISOLATED_CHECKS_ENABLED=False), self.assertRaises(WorkflowConflict):
            self.move(plan, 'run_checks')
        self.reviewer.is_active = False
        self.reviewer.save()
        with self.assertRaises(WorkflowConflict):
            self.move(plan, 'run_checks')
        self.reviewer.is_active = True
        self.reviewer.save()
        RemediationPlan.objects.filter(pk=plan.pk).update(expires_at=timezone.now())
        with self.assertRaises(WorkflowConflict):
            self.move(plan, 'run_checks')
        self.assertEqual(IsolatedRun.objects.get().status, 'ready')

    def test_timeout_no_retry_or_fallback(self):
        plan = self.grant('review_evidence')
        with patch('apps.dashboard.isolated_checks.subprocess.run',
                side_effect=subprocess.TimeoutExpired('worker', 3)) as spawn:
            self.move(plan, 'run_checks')
            self.assertEqual(IsolatedRun.objects.get().status, 'timeout')
            with self.assertRaises(WorkflowConflict):
                self.move(plan, 'run_checks')
            self.assertEqual(spawn.call_count, 1)
            self.assertEqual(spawn.call_args.kwargs['env'], {})

    def test_interrupted_grant_is_never_replayed(self):
        plan = self.grant('review_evidence')
        IsolatedRun.objects.update(status='running', started_at=timezone.now()-timedelta(minutes=1))
        expire_due()
        self.assertEqual(IsolatedRun.objects.get().status, 'aborted')
        with self.assertRaises(WorkflowConflict):
            self.move(plan, 'run_checks')

    def test_revocation_between_steps(self):
        plan = self.grant('review_evidence', 'inspect_container')
        def revoke(item):
            self.owner.user_permissions.clear()
            return {'status': 'complete', 'kind': item['kind']}
        with patch('apps.dashboard.isolated_checks.check', side_effect=revoke) as worker:
            self.move(plan, 'run_checks')
            self.assertEqual(IsolatedRun.objects.get().status, 'aborted')
            self.assertEqual(worker.call_count, 1)

    @skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL locks')
    def test_concurrent_claim(self):
        plan = self.grant('review_evidence')
        barrier = Barrier(2)

        def attempt():
            try:
                barrier.wait(timeout=10)
                self.move(plan, 'run_checks')
                return 'done'
            except WorkflowConflict:
                return 'blocked'
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(attempt) for _ in range(2)]
            self.assertCountEqual([f.result(timeout=20) for f in futures], ['done', 'blocked'])
        self.assertEqual(len(IsolatedRun.objects.get().results), 1)
