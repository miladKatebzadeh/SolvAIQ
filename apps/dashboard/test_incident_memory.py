import json
import os
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.collector.models import DockerMetric
from apps.incidents.models import Incident
from apps.incidents.services import incident_fingerprint
from .models import DiagnosticJob, PlanEvent, RecoveryCheck, RemediationPlan
from .workflow import incident_scope, propose, transition, verify_due
from .incident_memory import retrieve
from .diagnostic_jobs import diagnose_job


@override_settings(OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True, OPSHUB_DJANGO_UI_ENABLED=True,
    OPSHUB_RECOVERY_VERIFICATION_ENABLED=True, OPSHUB_RAG_INCIDENT_MEMORY_ENABLED=True,
    OPSHUB_DIAGNOSTIC_MCP_ENABLED=False, OPSHUB_WORKFLOW_POLICY='{}')
class IncidentMemoryTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID':''})
        env.start()
        self.addCleanup(env.stop)
        users = get_user_model().objects
        self.owner = users.create_user('memory-owner', is_staff=True)
        self.owner.user_permissions.add(*Permission.objects.filter(codename__in=[
            'add_diagnosticjob','add_remediationplan','change_incident']))
        self.peer = users.create_user('memory-peer', is_staff=True)
        self.peer.user_permissions.add(*Permission.objects.filter(codename__in=[
            'review_remediationplan','verify_remediationplan']))
        now = timezone.now()-timedelta(minutes=10)
        self.incident = Incident.objects.create(fingerprint=incident_fingerprint('docker','api','container_not_running'),
            source='docker', resource='api', title='Incident', first_seen=now,last_seen=now)
        with patch('django.utils.timezone.now',return_value=now):
            prior = self.job(status='complete')
            self.plan = propose(self.owner, prior.pk, steps='PRIVATE steps', rollback='Stop',
                verification='PRIVATE verification', actions=[dict(kind='review_evidence',
                    parameters={},rationale='PRIVATE rationale',evidence_index=0)])
            self.move('approve',self.peer)
            self.move('start',self.owner)
            self.move('report',self.owner)
        self.start = self.plan.events.get(to_state='verify').created_at

    def job(self, owner=None, status='complete'):
        return DiagnosticJob.objects.create(owner=owner or self.owner, incident=self.incident,
            question='PRIVATE question', status=status,
            finished_at=timezone.now() if status=='complete' else None,
            result={'engine_status':'ok','evidence':['PRIVATE evidence'],
                'root_cause':'PRIVATE unverified hypothesis','review_scope':incident_scope(self.incident)})

    def move(self, action, actor):
        self.plan=transition(actor,self.plan.pk,action=action,expected_state=self.plan.state,
            expected_digest=self.plan.digest,note='PRIVATE note')

    def confirmed(self, passed=True):
        self.incident.status='resolved'
        self.incident.resolved_at=self.start
        self.incident.save()
        for seconds in (60,120,180):
            stamp=self.start+timedelta(seconds=seconds)
            DockerMetric.objects.update_or_create(container_name='api',
                defaults={'timestamp':stamp,'status':'running'})
            with patch('django.utils.timezone.now',return_value=stamp):
                verify_due()
        self.assertEqual(RecoveryCheck.objects.get(plan=self.plan).status,'recovered')
        with patch('django.utils.timezone.now',return_value=self.start+timedelta(seconds=181)):
            self.move('pass' if passed else 'fail',self.peer)

    def recur(self):
        self.incident.occurrence_count+=1
        self.incident.status='open'
        self.incident.resolved_at=None
        self.incident.save()

    def test_verified_prior_occurrence_only_and_redacted_projection(self):
        self.confirmed()
        self.assertEqual(retrieve(self.job(),self.owner)['cases'],[])
        self.recur()
        before=list(PlanEvent.objects.filter(plan=self.plan).values_list('pk','from_state','to_state','digest'))
        data=retrieve(self.job(),self.owner)
        self.assertEqual(data['status'],'matched')
        self.assertEqual(data['cases'][0]['plan_id'],self.plan.pk)
        self.assertEqual(data['cases'][0]['prior_occurrence'],1)
        self.assertEqual(data['cases'][0]['recorded_action_kinds'],['review_evidence'])
        self.assertNotIn('PRIVATE',json.dumps(data))
        self.assertNotIn('memory-owner',json.dumps(data))
        self.assertEqual(list(PlanEvent.objects.filter(plan=self.plan).values_list('pk','from_state','to_state','digest')),before)
        self.assertEqual(PlanEvent.objects.filter(plan=self.plan,from_state='verify',to_state='verification_passed').count(),1)

    def test_failed_outcome_excluded_even_with_recovery(self):
        self.confirmed(passed=False)
        self.recur()
        self.assertEqual(retrieve(self.job(),self.owner)['cases'],[])

    def test_owner_permissions_scope_and_disabled(self):
        self.confirmed()
        self.recur()
        other=get_user_model().objects.create_user('other-memory',is_staff=True)
        other.user_permissions.set(self.owner.user_permissions.all())
        job=self.job()
        self.assertIsNone(retrieve(job,other))
        self.assertEqual(retrieve(self.job(other),other)['cases'],[])
        with self.settings(OPSHUB_RAG_INCIDENT_MEMORY_ENABLED=False):
            self.assertIsNone(retrieve(job,self.owner))
        with self.settings(OPSHUB_RECOVERY_VERIFICATION_ENABLED=False):
            self.assertIsNone(retrieve(job,self.owner))
        self.incident.severity='critical'
        self.incident.save()
        self.assertEqual(retrieve(self.job(),self.owner)['cases'],[])

    def test_digest_policy_missing_samples_and_approval_integrity(self):
        self.confirmed()
        self.recur()
        job=self.job()
        self.assertTrue(retrieve(job,self.owner)['cases'])
        with self.settings(OPSHUB_WORKFLOW_POLICY='{"docker":{"api":{"environment":"production"}}}'):
            self.assertEqual(retrieve(job,self.owner)['cases'],[])
        check=RecoveryCheck.objects.get(plan=self.plan)
        original=check.samples
        check.samples=original[:2]
        check.save(update_fields=['samples'])
        self.assertEqual(retrieve(job,self.owner)['cases'],[])
        check.samples=original
        check.save(update_fields=['samples'])
        approval=PlanEvent.objects.get(plan=self.plan,to_state='approved')
        actor_id=approval.actor_id_snapshot
        approval.actor_id_snapshot=str(self.owner.pk)
        approval.save(update_fields=['actor_id_snapshot'])
        self.assertEqual(retrieve(job,self.owner)['cases'],[])
        approval.actor_id_snapshot=actor_id
        approval.save(update_fields=['actor_id_snapshot'])
        RemediationPlan.objects.filter(pk=self.plan.pk).update(steps='changed')
        self.assertEqual(retrieve(job,self.owner)['cases'],[])

    def test_diagnostic_job_and_ui_projection(self):
        self.confirmed()
        self.recur()
        job=self.job(status='running')
        with patch('apps.dashboard.diagnostic_jobs.diagnose',return_value={
                'engine_status':'ok','reply':'{}','user_report':{'summary':'Result'}}) as diagnose:
            result=diagnose_job(job.pk)
        data=diagnose.call_args.kwargs['incident_memory']
        self.assertEqual(data,result['incident_memory'])
        self.assertFalse(diagnose.call_args.kwargs['allow_remediation'])
        self.assertEqual(data['cases'][0]['plan_id'],self.plan.pk)
        job.result=result
        job.status='complete'
        job.save(update_fields=['result','status'])
        self.client.force_login(self.owner)
        response=self.client.get(reverse('dashboard:diagnostic_detail',args=[job.pk]))
        self.assertContains(response,'Historical verified outcomes')
        self.assertContains(response,'review_evidence')
        self.assertNotContains(response,'PRIVATE rationale')
