import os
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.incidents.models import Incident
from apps.mcp.models import MCPTool
from apps.mcp.runtime import MCPSandboxExecutor
from apps.mcp.settings_service import save_settings
from .models import DiagnosticJob, RemediationPlan, PlanEvent
from .diagnostic_jobs import diagnose_job
from .workflow import (WorkflowConflict, incident_scope, propose, transition,
    expire_due, effective_state)

S = RemediationPlan.State


def give(user, *codenames):
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return get_user_model().objects.get(pk=user.pk)


@override_settings(OPSHUB_DJANGO_UI_ENABLED=True, OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True)
class WorkflowTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': '', 'OPSHUB_API_KEY': '', 'OPSHUB_DISABLE_LAYA': '1'})
        env.start()
        self.addCleanup(env.stop)
        users = get_user_model().objects
        self.owner = give(users.create_user('operator', is_staff=True),
            'add_diagnosticjob', 'add_remediationplan', 'change_incident',
            'review_remediationplan', 'verify_remediationplan')
        self.reviewer = give(users.create_user('reviewer', is_staff=True), 'review_remediationplan')
        self.verifier = give(users.create_user('verifier', is_staff=True), 'verify_remediationplan')
        self.outsider = users.create_user('outsider', is_staff=True)
        now = timezone.now()
        self.incident = Incident.objects.create(fingerprint='workflow-test', source='docker',
            resource='api', title='API stopped', first_seen=now, last_seen=now)
        self.job = self.fresh_job()

    def fresh_job(self):
        return DiagnosticJob.objects.create(owner=self.owner, incident=self.incident,
            question='Analyze API', status='complete', finished_at=timezone.now(),
            result={'engine_status': 'ok', 'summary': '<script>alert(1)</script>',
                'evidence': ['Observed failure'], 'review_scope': incident_scope(self.incident),
                'recommended_steps': ['Review evidence'], 'trace_id': 'trace-test'})

    def plan(self, job=None):
        return propose(self.owner, (job or self.job).pk, steps='Inspect service and follow approved runbook.',
            rollback='Stop and revert via change procedure.', verification='Review error rate and service health.',
            actions=[{ 'kind': 'review_evidence', 'parameters': {}, 'rationale': 'Review observed failure', 'evidence_index': 0 }])

    def move(self, plan, actor, action, **kwargs):
        return transition(actor, plan.pk, action=action,
            expected_state=kwargs.get('expected_state', plan.state),
            expected_digest=kwargs.get('expected_digest', plan.digest), note='Manual evidence and rationale')

    def test_full_manual_workflow_does_not_execute_or_resolve(self):
        with patch('apps.mcp.runtime.MCPSandboxExecutor.execute_tool_safe') as execute, patch(
            'apps.dashboard.diagnostic_jobs.diagnose') as diagnose:
            plan = self.plan()
            plan = self.move(plan, self.reviewer, 'approve')
            self.assertEqual(plan.state, S.APPROVED)
            plan = self.move(plan, self.owner, 'start')
            plan = self.move(plan, self.owner, 'report')
            plan = self.move(plan, self.verifier, 'pass')
            execute.assert_not_called()
            diagnose.assert_not_called()
        self.assertEqual(plan.state, S.PASSED)
        self.incident.refresh_from_db()
        self.assertEqual(self.incident.status, 'open')
        self.assertEqual(list(plan.events.values_list('to_state', flat=True)),
            [S.PROPOSED, S.APPROVED, S.MANUAL, S.VERIFY, S.PASSED])
        self.assertEqual(AuditEvent.objects.filter(resource_type='remediation_plan').count(), 5)

    def test_self_review_and_self_verification_forbidden_even_with_perms(self):
        plan = self.plan()
        with self.assertRaises(PermissionDenied):
            self.move(plan, self.owner, 'approve')
        plan = self.move(plan, self.reviewer, 'approve')
        plan = self.move(plan, self.owner, 'start')
        plan = self.move(plan, self.owner, 'report')
        with self.assertRaises(PermissionDenied):
            self.move(plan, self.owner, 'pass')
        self.assertEqual(self.move(plan, self.verifier, 'fail').state, S.FAILED)

    def test_no_bypass_replay_or_plan_tampering(self):
        plan = self.plan()
        with self.assertRaises(WorkflowConflict):
            self.move(plan, self.owner, 'start')
        with self.assertRaises(WorkflowConflict):
            self.move(plan, self.reviewer, 'approve', expected_digest='0'*64)
        approved = self.move(plan, self.reviewer, 'approve')
        with self.assertRaises(WorkflowConflict):
            self.move(plan, self.reviewer, 'approve')
        RemediationPlan.objects.filter(pk=plan.pk).update(steps='changed after approval')
        with self.assertRaises(WorkflowConflict):
            self.move(approved, self.owner, 'start')

    def test_expiry_and_occurrence_invalidation(self):
        plan = self.plan()
        RemediationPlan.objects.filter(pk=plan.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
        with self.assertRaises(WorkflowConflict):
            self.move(plan, self.reviewer, 'approve')
        plan.refresh_from_db()
        self.assertEqual(plan.state, S.EXPIRED)
        next_plan = self.plan(self.fresh_job())
        Incident.objects.filter(pk=self.incident.pk).update(occurrence_count=2)
        with self.assertRaises(WorkflowConflict):
            self.move(next_plan, self.reviewer, 'approve')
        next_plan.refresh_from_db()
        self.assertEqual(next_plan.state, S.INVALIDATED)
        self.assertEqual(next_plan.events.last().actor, 'system')

    def test_expiry_sweep_and_unique_active_plan(self):
        plan = self.plan()
        second_job = self.fresh_job()
        with self.assertRaises(WorkflowConflict):
            self.plan(second_job)
        RemediationPlan.objects.filter(pk=plan.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(expire_due(), 1)
        self.assertEqual(expire_due(), 0)
        self.assertEqual(self.plan(second_job).state, S.PROPOSED)

    def test_stale_offline_unscoped_and_resolved_reports_rejected(self):
        for result in [{}, {'engine_status':'offline', 'evidence':['error'],
                'review_scope':incident_scope(self.incident)},
                {'engine_status':'ok', 'evidence':[]}]:
            self.job.result = result
            self.job.save(update_fields=['result'])
            with self.assertRaises(WorkflowConflict):
                self.plan()
        self.job = self.fresh_job()
        self.job.finished_at = timezone.now()-timedelta(hours=2)
        self.job.save(update_fields=['finished_at'])
        with self.assertRaises(WorkflowConflict):
            self.plan()
        self.job = self.fresh_job()
        Incident.objects.filter(pk=self.incident.pk).update(status='resolved')
        with self.assertRaises(WorkflowConflict):
            self.plan()

    def test_revoked_approver_cannot_authorize_start(self):
        plan = self.move(self.plan(), self.reviewer, 'approve')
        self.reviewer.user_permissions.clear()
        with self.assertRaises(WorkflowConflict):
            self.move(plan, self.owner, 'start')
        plan.refresh_from_db()
        self.assertEqual(plan.state, S.APPROVED)

    def test_job_worker_captures_server_scope_and_never_executes(self):
        with patch('apps.dashboard.diagnostic_jobs.diagnose', return_value={'engine_status':'ok',
            'user_report': {'evidence':['Observed failure']}}) as diagnose:
            report = diagnose_job(self.job.pk)
        self.assertEqual(report['review_scope'], incident_scope(self.incident))
        self.assertFalse(diagnose.call_args.kwargs['allow_remediation'])

    def test_ui_permissions_csrf_and_escaping(self):
        plan = self.plan()
        path = reverse('dashboard:plan_detail', args=[plan.pk])
        action = reverse('dashboard:plan_transition', args=[plan.pk])
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(path).status_code, 404)
        self.client.force_login(self.reviewer)
        self.assertContains(self.client.get(path), '&lt;script&gt;alert(1)&lt;/script&gt;')
        self.assertEqual(self.client.get(action).status_code, 405)
        data = {'action':'approve', 'expected_state':plan.state, 'expected_digest':plan.digest,
            'note':'Review complete', 'confirm':'on', 'actor':'spoof'}
        secure = Client(enforce_csrf_checks=True)
        secure.force_login(self.reviewer)
        self.assertEqual(secure.post(action, data).status_code, 403)
        self.assertEqual(self.client.post(action, data).status_code, 302)
        plan.refresh_from_db()
        self.assertEqual(plan.events.last().actor, 'reviewer')

    def test_ui_submission_requires_confirmation_and_owner(self):
        path = reverse('dashboard:plan_create', args=[self.job.pk])
        self.client.force_login(self.owner)
        data = {'steps':'Manual plan', 'rollback':'Stop', 'verification':'Check status',
            'actions-TOTAL_FORMS':'1', 'actions-INITIAL_FORMS':'0', 'actions-0-kind':'review_evidence',
            'actions-0-evidence_index':'0', 'actions-0-rationale':'Review observed failure'}
        self.assertEqual(self.client.post(path, data).status_code, 400)
        self.assertFalse(RemediationPlan.objects.exists())
        data['confirm'] = 'on'
        self.assertEqual(self.client.post(path, data).status_code, 302)

    def test_legacy_executor_and_api_blocked_in_controlled_mode(self):
        with patch.object(MCPSandboxExecutor, '_execute_local') as local, patch.object(
            MCPSandboxExecutor, '_execute_in_container') as docker:
            result = MCPSandboxExecutor.execute_tool_safe('print("test")', {'SANDBOX':'local'})
            self.assertFalse(result['success'])
            local.assert_not_called()
            docker.assert_not_called()
        tool = MCPTool.objects.create(name='active-test', status='active', code='print("test")')
        with patch('apps.mcp.views.MCPSandboxExecutor.execute_tool_safe') as execute:
            self.assertEqual(self.client.post(f'/api/mcp/tools/{tool.pk}/run/', {'target':'api'}).status_code, 403)
            execute.assert_not_called()
        self.assertEqual(save_settings({'auto_remediate':'1'}).status_code, 409)

    @override_settings(OPSHUB_CONTROLLED_WORKFLOW_ENABLED=False)
    def test_opt_in_disabled(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse('dashboard:plans')).status_code, 404)
        with self.assertRaises(PermissionDenied):
            self.plan()
