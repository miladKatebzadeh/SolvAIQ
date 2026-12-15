import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.incidents.models import Incident
from .models import DiagnosticJob, RemediationPlan, RemediationRehearsal
from .workflow import propose, transition, incident_scope, WorkflowConflict, _digest
from .remediation_rehearsal import panel, grant, simulate
from .test_workflow_policy import rules

INVENTORY=json.dumps({'docker':{'api':{'environment':'staging','container_id':'a'*64}}})
CONFIG=dict(OPSHUB_DJANGO_UI_ENABLED=True,OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True,
    OPSHUB_REMEDIATION_REHEARSAL_ENABLED=True,
    OPSHUB_REMEDIATION_REHEARSAL_TARGETS=INVENTORY,OPSHUB_WORKFLOW_POLICY=rules())


class Fixture:
    fixture_fingerprint = 'rehearsal-api'

    def setUp(self):
        super().setUp()
        env=patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':'','OPSHUB_API_KEY':''})
        env.start()
        self.addCleanup(env.stop)
        users=get_user_model().objects
        self.owner=users.create_user('rehearsal-owner',is_staff=True)
        self.reviewer=users.create_user('rehearsal-reviewer',is_staff=True)
        self.outsider=users.create_user('rehearsal-other',is_staff=True)
        self.owner.user_permissions.add(*Permission.objects.filter(codename__in=[
            'add_diagnosticjob','add_remediationplan','change_incident','run_remediationrehearsal']))
        self.reviewer.user_permissions.add(*Permission.objects.filter(codename__in=[
            'review_remediationplan','review_remediationrehearsal']))
        self.owner.groups.add(Group.objects.create(name='OpsHub Change Operators'))
        self.reviewer.groups.add(Group.objects.create(name='OpsHub Change Reviewers'))
        now=timezone.now()
        self.incident=Incident.objects.create(source='docker',resource='api',fingerprint=self.fixture_fingerprint,
            title='Observed failure',first_seen=now,last_seen=now)
        self.job=DiagnosticJob.objects.create(owner=self.owner,incident=self.incident,
            question='Analyze',status='complete',finished_at=now,
            result={'engine_status':'ok','evidence':['Observed failure'],'review_scope':incident_scope(self.incident)})
        self.plan=propose(self.owner,self.job.pk,steps='Manual restart only after review',
            rollback='Stop and use verified change procedure',verification='Verify service health',
            actions=[{'kind':'restart_container','parameters':{},'rationale':'Review','evidence_index':0}])
        self.plan=transition(self.reviewer,self.plan.pk,action='approve',
            expected_state=self.plan.state,expected_digest=self.plan.digest,note='Manual approval')

    def make_grant(self):
        preview=panel(self.plan,self.reviewer)
        return grant(self.reviewer,self.plan.pk,preview['revision'])


@override_settings(**CONFIG)
class RehearsalTests(Fixture,TestCase):
    def test_two_explicit_steps_no_infrastructure_action(self):
        before=list(self.plan.events.values())
        with patch('apps.mcp.runtime.MCPSandboxExecutor.execute_tool_safe') as legacy,patch(
                'apps.dashboard.diagnostic_jobs.diagnose') as model:
            preview=panel(self.plan,self.reviewer)
            self.assertEqual(preview['target']['container_id'],'a'*64)
            self.assertTrue(preview['can_grant'])
            with self.assertRaises(PermissionDenied):
                grant(self.owner,self.plan.pk,preview['revision'])
            with self.assertRaises(WorkflowConflict):
                simulate(self.owner,self.plan.pk,preview['revision'])
            row=self.make_grant()
            self.assertLessEqual(row.expires_at,self.plan.expires_at)
            self.assertLessEqual(row.expires_at,timezone.now()+timedelta(minutes=5))
            self.assertTrue(panel(self.plan,self.owner)['can_run'])
            with self.assertRaises(PermissionDenied):
                simulate(self.reviewer,self.plan.pk,row.revision)
            receipt=simulate(self.owner,self.plan.pk,row.revision)
            self.assertEqual(receipt.result,{'schema_version':1,'status':'simulated','kind':'restart_container',
                'execution_authorized':False,'provider_called':False,'target_verified':False,'recovery_verified':False})
            with self.assertRaises(WorkflowConflict):
                simulate(self.owner,self.plan.pk,row.revision)
            with self.assertRaises(WorkflowConflict):
                self.make_grant_again(preview['revision'])
            legacy.assert_not_called()
            model.assert_not_called()
        self.plan.refresh_from_db()
        self.incident.refresh_from_db()
        self.assertEqual(self.plan.state,'approved')
        self.assertEqual(self.incident.status,'open')
        self.assertEqual(before,list(self.plan.events.values()))
        self.assertEqual(RemediationRehearsal.objects.count(),1)
        self.assertEqual(AuditEvent.objects.filter(resource_type='remediation_rehearsal').count(),2)

    def make_grant_again(self,revision):
        return grant(self.reviewer,self.plan.pk,revision)

    def test_inventory_strict_and_revision_binding(self):
        preview=panel(self.plan,self.reviewer)
        for raw in ('{}','bad','{"docker":{"api":{"environment":"staging","container_id":"short"}}}',
            INVENTORY.replace('staging','production'),INVENTORY.replace('api','API'),
            '{"docker":{"api":{"environment":"staging","environment":"staging","container_id":"'+('a'*64)+'"}}}'):
            with self.settings(OPSHUB_REMEDIATION_REHEARSAL_TARGETS=raw),self.assertRaises(WorkflowConflict):
                grant(self.reviewer,self.plan.pk,preview['revision'])
        changed=INVENTORY.replace('a'*64,'b'*64)
        with self.settings(OPSHUB_REMEDIATION_REHEARSAL_TARGETS=changed),self.assertRaises(WorkflowConflict):
            grant(self.reviewer,self.plan.pk,preview['revision'])
        row=self.make_grant()
        with self.settings(OPSHUB_REMEDIATION_REHEARSAL_TARGETS=changed),self.assertRaises(WorkflowConflict):
            simulate(self.owner,self.plan.pk,row.revision)
        self.assertIsNone(RemediationRehearsal.objects.get(pk=row.pk).simulated_at)

    def test_revocation_expiry_policy_and_scope(self):
        row=self.make_grant()
        with self.settings(OPSHUB_REMEDIATION_REHEARSAL_ENABLED=False),self.assertRaises(PermissionDenied):
            simulate(self.owner,self.plan.pk,row.revision)
        with patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':'hosted'}),self.assertRaises(PermissionDenied):
            simulate(self.owner,self.plan.pk,row.revision)
        with self.settings(OPSHUB_WORKFLOW_POLICY=rules(environment='production')),self.assertRaises(WorkflowConflict):
            simulate(self.owner,self.plan.pk,row.revision)
        perm=Permission.objects.get(codename='review_remediationrehearsal')
        self.reviewer.user_permissions.remove(perm)
        with self.assertRaises(PermissionDenied):
            simulate(self.owner,self.plan.pk,row.revision)
        self.reviewer.user_permissions.add(perm)
        Incident.objects.filter(pk=self.incident.pk).update(occurrence_count=2)
        with self.assertRaises(WorkflowConflict):
            simulate(self.owner,self.plan.pk,row.revision)
        Incident.objects.filter(pk=self.incident.pk).update(occurrence_count=1)
        with patch('apps.dashboard.remediation_rehearsal.timezone.now',return_value=row.expires_at):
            with self.assertRaises(WorkflowConflict):
                simulate(self.owner,self.plan.pk,row.revision)
        self.assertIsNone(RemediationRehearsal.objects.get(pk=row.pk).simulated_at)

    def test_tampered_plan_or_grant_and_advisory(self):
        row=self.make_grant()
        RemediationPlan.objects.filter(pk=self.plan.pk).update(steps='modified')
        with self.assertRaises(WorkflowConflict):
            simulate(self.owner,self.plan.pk,row.revision)
        RemediationPlan.objects.filter(pk=self.plan.pk).update(steps=self.plan.steps)
        Incident.objects.filter(pk=self.incident.pk).update(metadata={'ml_advisory':True})
        with self.assertRaises(WorkflowConflict):
            simulate(self.owner,self.plan.pk,row.revision)
        Incident.objects.filter(pk=self.incident.pk).update(metadata={})
        RemediationRehearsal.objects.filter(pk=row.pk).update(target={'kind':'retry_build'})
        with self.assertRaises(WorkflowConflict):
            simulate(self.owner,self.plan.pk,row.revision)

    def test_manual_start_disables_rehearsal(self):
        row=self.make_grant()
        transition(self.owner,self.plan.pk,action='start',expected_state=self.plan.state,
            expected_digest=self.plan.digest,note='Manual work started')
        with self.assertRaises(WorkflowConflict):
            simulate(self.owner,self.plan.pk,row.revision)

    def test_http_confirmation_csrf_and_separate_permissions(self):
        detail=reverse('dashboard:plan_detail',args=[self.plan.pk])
        url=reverse('dashboard:plan_rehearsal',args=[self.plan.pk])
        browser=Client(enforce_csrf_checks=True)
        browser.force_login(self.reviewer)
        page=browser.get(detail)
        self.assertContains(page,'Grant one rehearsal')
        revision=panel(self.plan,self.reviewer)['revision']
        data={'action':'grant','revision':revision,'confirm':'yes'}
        self.assertEqual(browser.get(url).status_code,405)
        self.assertEqual(browser.post(url,data).status_code,403)
        data['csrfmiddlewaretoken']=browser.cookies['csrftoken'].value
        self.assertEqual(browser.post(url,{**data,'confirm':'no'}).status_code,400)
        self.assertEqual(browser.post(url,data).status_code,302)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(detail),'Consume rehearsal grant')
        row=RemediationRehearsal.objects.get(plan=self.plan)
        self.assertEqual(self.client.post(url,{'action':'simulate','revision':row.revision,'confirm':'yes'}).status_code,302)
        self.client.force_login(self.outsider)
        self.assertIn(self.client.post(url,{'action':'simulate','revision':row.revision,'confirm':'yes'}).status_code,(403,404))


@skipUnless(connection.vendor=='postgresql','PostgreSQL row locks required')
@override_settings(**CONFIG)
class RehearsalConcurrencyTests(Fixture,TransactionTestCase):
    def test_one_receipt_under_concurrent_consumption(self):
        row=self.make_grant()
        gate=Barrier(2)
        def attempt(_):
            close_old_connections()
            try:
                actor=get_user_model().objects.get(pk=self.owner.pk)
                gate.wait(timeout=10)
                try:
                    simulate(actor,self.plan.pk,row.revision)
                except WorkflowConflict:
                    return 'rejected'
                return 'simulated'
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(attempt,range(2)))
        self.assertCountEqual(outcomes,['simulated','rejected'])
        self.assertEqual(AuditEvent.objects.filter(action='remediation_rehearsal_simulated').count(),1)
