import os
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.collector.models import DockerMetric, JenkinsBuild, PrometheusAlert, SourceHeartbeat
from apps.incidents.models import Incident
from apps.incidents.services import alert_label_key, incident_fingerprint
from .models import DiagnosticJob, RecoveryCheck
from .workflow import WorkflowConflict, actions_for, incident_scope, propose, transition, verify_due


@override_settings(OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True, OPSHUB_DJANGO_UI_ENABLED=True,
    OPSHUB_RECOVERY_VERIFICATION_ENABLED=True, OPSHUB_WORKFLOW_POLICY='{}')
class RecoveryTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': ''})
        env.start()
        self.addCleanup(env.stop)
        users = get_user_model().objects
        self.owner = users.create_user('owner', is_staff=True)
        self.owner.user_permissions.add(*Permission.objects.filter(codename__in=[
            'add_diagnosticjob', 'add_remediationplan', 'change_incident', 'verify_remediationplan']))
        self.peer = users.create_user('peer', is_staff=True)
        self.peer.user_permissions.add(*Permission.objects.filter(codename__in=[
            'review_remediationplan', 'verify_remediationplan']))

    def move(self, action, actor=None):
        return transition(actor or self.peer, self.plan.pk, action=action, expected_state=self.plan.state,
            expected_digest=self.plan.digest, note='Reviewed the outcome')

    def report(self, source='docker', condition='container_not_running', key=''):
        now = timezone.now()
        self.incident = Incident.objects.create(fingerprint=incident_fingerprint(source, 'api', condition),
            source=source, resource='api', title='Service issue', last_occurrence_key=key,
            first_seen=now, last_seen=now)
        job = DiagnosticJob.objects.create(owner=self.owner, incident=self.incident,
            question='Investigate', status='complete', finished_at=now,
            result={'engine_status': 'ok', 'evidence': ['Observed'],
                'review_scope': incident_scope(self.incident)})
        self.plan = propose(self.owner, job.pk, steps='Check', rollback='Stop', verification='Confirm',
            actions=[dict(kind='review_evidence', parameters={}, rationale='Review', evidence_index=0)])
        self.plan = self.move('approve')
        self.plan = self.move('start', self.owner)
        self.plan = self.move('report', self.owner)
        self.start = self.plan.events.get(to_state='verify').created_at
        self.incident.status = 'resolved'
        self.incident.resolved_at = self.start
        self.incident.save()

    def at(self, seconds):
        return self.start + timedelta(seconds=seconds)

    def tick(self, seconds):
        with patch('django.utils.timezone.now', return_value=self.at(seconds)):
            self.assertEqual(verify_due(), 1)
            self.assertEqual(verify_due(), 0)
        return RecoveryCheck.objects.get()

    def docker(self, seconds, **kwargs):
        DockerMetric.objects.update_or_create(container_name='api',
            defaults={'timestamp': self.at(seconds), 'status': 'running', **kwargs})
        return self.tick(seconds)

    def stable(self):
        self.report()
        for t in (60, 120, 180):
            check = self.docker(t)
        self.assertEqual(check.status, 'recovered')

    def test_independent_pass_requires_fresh_evidence(self):
        self.stable()
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.state, 'verify')
        with patch('django.utils.timezone.now', return_value=self.at(181)):
            self.assertIn('pass', dict(actions_for(self.plan, self.peer)))
            with self.assertRaises(PermissionDenied):
                self.move('pass', self.owner)
            self.assertEqual(self.move('pass').state, 'verification_passed')

    def test_recurrence_blocks_even_after_success(self):
        self.stable()
        self.incident.occurrence_count += 1
        self.incident.save()
        with patch('django.utils.timezone.now', return_value=self.at(182)):
            with self.assertRaises(WorkflowConflict):
                self.move('pass')
            self.assertEqual(RecoveryCheck.objects.get().status, 'recurred')
            self.assertEqual(self.move('fail').state, 'verification_failed')

    def test_expiry_and_disabled_enrollment_cannot_bypass_gate(self):
        self.report()
        with self.settings(OPSHUB_RECOVERY_VERIFICATION_ENABLED=False):
            self.assertEqual(self.tick(1800).status, 'expired')
            with self.assertRaises(WorkflowConflict):
                self.move('pass')
            self.assertEqual(self.move('cancel', self.owner).state, 'cancelled')

    def test_missing_stale_duplicate_and_future_data(self):
        self.report()
        DockerMetric.objects.create(container_name='other', timestamp=self.at(60), status='running')
        self.assertEqual(self.tick(60).status, 'unknown')
        self.docker(120)
        self.assertEqual(len(self.tick(180).samples), 1)
        self.assertEqual(self.tick(240).status, 'unknown')
        DockerMetric.objects.update(timestamp=self.at(360))
        self.assertEqual(self.tick(300).status, 'unknown')

    def test_stale_recheck_persists_denial(self):
        self.stable()
        with patch('django.utils.timezone.now', return_value=self.at(280)):
            with self.assertRaises(WorkflowConflict):
                self.move('pass')
        self.assertEqual(RecoveryCheck.objects.get().status, 'unknown')

    def test_healthcheck_restart_and_oom_reset_streak(self):
        self.report(condition='container_healthcheck')
        self.assertEqual(self.docker(60).status, 'unhealthy')
        health = {'health_status': 'healthy'}
        self.docker(120, raw_stats=health)
        self.docker(180, raw_stats=health)
        self.assertEqual(len(self.docker(240, restart_count=1).samples), 1)
        self.assertEqual(self.docker(300, oom_killed=True).status, 'unhealthy')

    def test_jenkins_requires_new_success_and_distinct_collection_cycles(self):
        self.report('jenkins', 'job_failure', '7')
        row = JenkinsBuild.objects.create(job_name='api', build_number=7,
            result='SUCCESS', updated_at=self.at(20))
        SourceHeartbeat.objects.create(source='jenkins', last_success=self.at(60))
        self.assertEqual(self.tick(60).status, 'unknown')
        row.build_number, row.updated_at = 8, self.at(80)
        row.save()
        SourceHeartbeat.objects.update(last_success=self.at(120))
        self.assertEqual(len(self.tick(120).samples), 1)
        SourceHeartbeat.objects.update(last_success=self.at(150))
        self.assertEqual(len(self.tick(150).samples), 1)
        for t in (180, 240, 300):
            JenkinsBuild.objects.update(updated_at=self.at(t))
            SourceHeartbeat.objects.update(last_success=self.at(t))
            check = self.tick(t)
        self.assertEqual(check.status, 'recovered')

    def test_alert_label_isolation(self):
        row = PrometheusAlert(metric_name='api', labels={'node': 'a'}, metric_type='alertmanager')
        self.report('alertmanager', 'alertmanager:api:' + alert_label_key(row))
        row.labels, row.updated_at = {'node': 'b'}, self.at(60)
        row.save()
        self.assertEqual(self.tick(60).status, 'unknown')
        row.labels, row.updated_at, row.alert_status = {'node': 'a'}, self.at(120), 'FIRING'
        row.save()
        self.assertEqual(self.tick(120).status, 'unhealthy')

    def test_prometheus_normal_requires_ledger_resolution(self):
        self.report('prometheus', 'generic:api')
        self.incident.status = 'open'
        self.incident.save()
        PrometheusAlert.objects.create(metric_name='api', alert_status='NORMAL', updated_at=self.at(60))
        self.assertEqual(self.tick(60).status, 'pending')

    @override_settings(OPSHUB_RECOVERY_VERIFICATION_ENABLED=False)
    def test_manual_compatibility(self):
        self.report()
        self.assertFalse(RecoveryCheck.objects.exists())
        self.assertEqual(self.move('pass').state, 'verification_passed')
