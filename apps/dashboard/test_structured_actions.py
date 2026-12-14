import json
import os
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.incidents.models import Incident
from apps.mcp.action_schema import (ActionError, bind_actions, catalog_for,
    model_candidates, validate_snapshot)
from .diagnostic_jobs import diagnose_job
from .models import DiagnosticJob, RemediationPlan
from .workflow import WorkflowConflict, _digest, incident_scope, propose, transition


def candidate(kind='review_evidence', parameters=None, **extra):
    return {'kind': kind, 'parameters': {} if parameters is None else parameters,
        'rationale': 'Review the observed condition.', **extra}


def selection(kind='review_evidence', parameters=None, **extra):
    return candidate(kind, parameters, evidence_index=0, **extra)


def reply(items, **extra):
    return json.dumps({'incident_detected': True, 'action_candidates': items, **extra})


class CatalogTests(SimpleTestCase):
    scope = {'incident_id': 17, 'source': 'docker', 'resource': 'api'}
    evidence = ['Container exited.']

    def test_source_catalog_and_server_binding(self):
        self.assertIn('restart_container', catalog_for('docker'))
        self.assertNotIn('retry_build', catalog_for('docker'))
        self.assertNotIn('restart_container', catalog_for('jenkins'))
        rows = bind_actions([selection('restart_container')], self.scope, self.evidence)
        self.assertEqual(rows[0]['target'], self.scope)
        self.assertEqual(rows[0]['evidence_text'], self.evidence[0])
        self.assertEqual(rows[0]['effect'], 'change')
        validate_snapshot(rows, self.scope, self.evidence)

    def test_invalid_parameters_and_cross_source_actions(self):
        for row in [
            selection('retry_build'), selection('unknown'), selection('restart_container', {'command': 'x'}),
            selection('observe_metrics', {'window_minutes': True}),
            selection('observe_metrics', {'window_minutes': 5.0}),
            selection('observe_metrics', {'window_minutes': 61}),
            selection('observe_metrics'), selection(target={'resource': 'other'}),
            selection(url='http://example.invalid'), selection(code='x'),
            {**selection(), 'evidence_index': -1}, {**selection(), 'evidence_index': True},
            {**selection(), 'evidence_index': 1}, {**selection(), 'rationale': '   '},
        ]:
            with self.subTest(row=row), self.assertRaises(ActionError):
                bind_actions([row], self.scope, self.evidence)
        for items in [[], [selection()]*2, [selection()]*4, {}]:
            with self.assertRaises(ActionError):
                bind_actions(items, self.scope, self.evidence)
        for window in (5, 60):
            result = bind_actions([selection('observe_metrics', {'window_minutes': window})],
                self.scope, self.evidence)
            self.assertEqual(result[0]['parameters']['window_minutes'], window)

    def test_model_candidates_fail_closed_without_executing(self):
        good = candidate('inspect_container')
        self.assertEqual(model_candidates(reply([good]), 'docker'), [good])
        for raw in [
            'not json', reply([good, candidate('retry_build')]), reply([good, good]),
            reply([candidate(target='other')]), reply([candidate('observe_metrics', {'window_minutes': '5'})]),
            reply([good], tool_name='unsafe'), reply([good], tool_target='other'),
            json.dumps({'incident_detected': False, 'action_candidates': [good]}),
            reply([good]*4), reply({'kind': 'inspect_container'}),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(model_candidates(raw, 'docker'), [])

    def test_snapshot_tampering_even_without_digest(self):
        rows = bind_actions([selection()], self.scope, self.evidence)
        rows[0]['target']['resource'] = 'other'
        with self.assertRaises(ActionError):
            validate_snapshot(rows, self.scope, self.evidence)


@override_settings(OPSHUB_DJANGO_UI_ENABLED=True, OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True)
class StructuredWorkflowTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': '', 'OPSHUB_DISABLE_LAYA': '1'})
        env.start()
        self.addCleanup(env.stop)
        users = get_user_model().objects
        self.owner = users.create_user('structured-owner', is_staff=True)
        self.owner.user_permissions.add(*Permission.objects.filter(codename__in=[
            'add_diagnosticjob', 'add_remediationplan', 'change_incident']))
        self.reviewer = users.create_user('structured-reviewer', is_staff=True)
        self.reviewer.user_permissions.add(Permission.objects.get(codename='review_remediationplan'))
        now = timezone.now()
        self.incident = Incident.objects.create(fingerprint='structured-test', source='docker',
            resource='api', title='API stopped', first_seen=now, last_seen=now)
        self.job = DiagnosticJob.objects.create(owner=self.owner, incident=self.incident,
            question='Analyze failure', status='complete', finished_at=now,
            result={'engine_status': 'ok', 'evidence': ['Container exited.'],
                'review_scope': incident_scope(self.incident)})

    def plan(self, actions):
        return propose(self.owner, self.job.pk, steps='Manual review', rollback='Stop',
            verification='Check current health', actions=actions)

    def approve(self, plan):
        return transition(self.reviewer, plan.pk, action='approve',
            expected_state=plan.state, expected_digest=plan.digest, note='Reviewed')

    def test_plan_snapshot_is_covered_by_digest(self):
        plan = self.plan([selection('inspect_container'), selection('observe_metrics', {'window_minutes': 15})])
        self.assertEqual(plan.schema_version, 2)
        self.assertEqual(len(plan.action_snapshot), 2)
        self.assertEqual(plan.action_snapshot[0]['target']['resource'], self.incident.resource)
        self.assertEqual(plan.digest, _digest(plan))
        self.assertEqual(self.approve(plan).state, 'approved')

    def test_invalid_selection_never_creates_plan(self):
        with self.assertRaises(WorkflowConflict):
            self.plan([selection('retry_build')])
        self.assertFalse(RemediationPlan.objects.exists())

    def test_revalidation_blocks_even_recomputed_digest(self):
        plan = self.plan([selection()])
        plan.action_snapshot[0]['target']['resource'] = 'different'
        plan.digest = _digest(plan)
        plan.save(update_fields=['action_snapshot', 'digest'])
        with self.assertRaises(WorkflowConflict):
            self.approve(plan)
        plan.refresh_from_db()
        self.assertEqual(plan.state, 'proposed')

    def test_legacy_schema_one_remains_manual_reviewable(self):
        plan = RemediationPlan(job=self.job, incident=self.incident, owner=self.owner,
            scope=incident_scope(self.incident), report_snapshot={'evidence': ['Container exited.']},
            steps='Legacy manual plan', rollback='Stop', verification='Check',
            expires_at=timezone.now()+timedelta(minutes=20))
        plan.digest = _digest(plan)
        plan.save()
        self.assertEqual(plan.schema_version, 1)
        self.assertEqual(self.approve(plan).state, 'approved')

    def test_diagnostic_report_hints_are_optional_and_read_only(self):
        with patch('apps.dashboard.diagnostic_jobs.diagnose', return_value={
            'engine_status': 'ok', 'reply': reply([candidate('inspect_container')]),
            'user_report': {'evidence': ['Container exited.']}}) as diagnose:
            report = diagnose_job(self.job.pk)
        self.assertEqual(report['action_candidates'], [candidate('inspect_container')])
        self.assertFalse(diagnose.call_args.kwargs['allow_remediation'])
        self.assertFalse(RemediationPlan.objects.exists())

    def test_formset_requires_evidence_and_bounded_fields(self):
        self.client.force_login(self.owner)
        path = reverse('dashboard:plan_create', args=[self.job.pk])
        data = {'steps': 'Review', 'rollback': 'Stop', 'verification': 'Check', 'confirm': 'on',
            'actions-TOTAL_FORMS': '1', 'actions-INITIAL_FORMS': '0',
            'actions-0-kind': 'observe_metrics', 'actions-0-evidence_index': '0',
            'actions-0-rationale': 'Compare the metric trend'}
        self.assertEqual(self.client.post(path, data).status_code, 400)
        self.assertFalse(RemediationPlan.objects.exists())
        data['actions-0-window_minutes'] = '15'
        data['actions-0-evidence_index'] = '99'
        self.assertEqual(self.client.post(path, data).status_code, 400)
        data['actions-0-evidence_index'] = '0'
        data['actions-0-target'] = 'spoofed'
        self.assertEqual(self.client.post(path, data).status_code, 302)
        plan = RemediationPlan.objects.get()
        self.assertEqual(plan.action_snapshot[0]['target']['resource'], 'api')
        self.assertEqual(plan.action_snapshot[0]['parameters'], {'window_minutes': 15})
