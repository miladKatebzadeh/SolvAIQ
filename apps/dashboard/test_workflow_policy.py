import json
import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.incidents.models import Incident
from .models import DiagnosticJob, RemediationPlan
from .workflow import WorkflowConflict, _digest, actions_for, incident_scope, propose, transition


def rules(**overrides):
    return json.dumps({'docker': {'api': {
        'environment': 'staging', 'blast_radius': 1, 'allow': ['restart_container'],
        'rollback_verified': ['restart_container'], **overrides}}})


@override_settings(OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True, OPSHUB_DJANGO_UI_ENABLED=True,
    OPSHUB_WORKFLOW_POLICY=rules())
class PolicyTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': ''})
        env.start()
        self.addCleanup(env.stop)
        users = get_user_model().objects
        self.owner = users.create_user('operator', is_staff=True)
        self.owner.user_permissions.add(*Permission.objects.filter(codename__in=[
            'add_diagnosticjob', 'add_remediationplan', 'change_incident']))
        self.owner.groups.add(Group.objects.create(name='OpsHub Change Operators'))
        self.reviewer = users.create_user('reviewer', is_staff=True)
        self.reviewer.user_permissions.add(Permission.objects.get(codename='review_remediationplan'))
        self.reviewer.groups.add(Group.objects.create(name='OpsHub Change Reviewers'))
        now = timezone.now()
        incident = Incident.objects.create(fingerprint='policy', source='docker', resource='api',
            title='Stopped', first_seen=now, last_seen=now)
        self.job = DiagnosticJob.objects.create(owner=self.owner, incident=incident,
            question='Analyze', status='complete', finished_at=now,
            result={'engine_status': 'ok', 'evidence': ['Stopped'], 'environment': 'development',
                'blast_radius': 1, 'review_scope': incident_scope(incident)})

    def submit(self, kind='restart_container', rollback='Restore the previous release'):
        return propose(self.owner, self.job.pk, steps='Follow runbook', rollback=rollback,
            verification='Check health', actions=[dict(kind=kind, parameters={},
                rationale='Investigate', evidence_index=0)])

    def move(self, plan, action):
        actor = self.reviewer if action in ('approve', 'reject') else self.owner
        return transition(actor, plan.pk, action=action, expected_state=plan.state,
            expected_digest=plan.digest, note='Checked against runbook')

    def test_fail_closed_despite_report_hints(self):
        for policy in ['{}', 'bad', '[]', rules(environment='production'), rules(environment='prod'),
                rules(blast_radius=True), rules(blast_radius=2), rules(allow=[]),
                rules(rollback_verified=[]), rules(allow='restart_container'),
                rules().replace('"api"', '"other"')]:
            with self.subTest(policy=policy), self.settings(OPSHUB_WORKFLOW_POLICY=policy):
                with self.assertRaises(WorkflowConflict):
                    self.submit()
        with self.assertRaises(WorkflowConflict):
            self.submit(rollback='N/A')
        self.owner.groups.clear()
        with self.assertRaises(WorkflowConflict):
            self.submit()
        self.assertFalse(RemediationPlan.objects.exists())

    def test_change_requires_independent_group_and_rejection_stays_available(self):
        plan = self.submit()
        self.reviewer.groups.clear()
        self.assertNotIn('approve', dict(actions_for(plan, self.reviewer)))
        with self.assertRaises(WorkflowConflict):
            self.move(plan, 'approve')
        self.assertEqual(self.move(plan, 'reject').state, 'rejected')

    def test_policy_drift_and_revocation(self):
        plan = self.submit()
        with self.settings(OPSHUB_WORKFLOW_POLICY=rules(environment='development')):
            with self.assertRaisesRegex(WorkflowConflict, 'Policy changed'):
                self.move(plan, 'approve')
        plan = self.move(plan, 'approve')
        with self.settings(OPSHUB_WORKFLOW_POLICY=rules(environment='production')):
            with self.assertRaises(WorkflowConflict):
                self.move(plan, 'start')
        self.reviewer.groups.clear()
        with self.assertRaises(WorkflowConflict):
            self.move(plan, 'start')
        self.assertEqual(self.move(plan, 'cancel').state, 'cancelled')

    def test_manual_start(self):
        plan = self.submit()
        self.assertEqual(plan.policy_snapshot['risk'], 'high')
        self.assertEqual(self.move(self.move(plan, 'approve'), 'start').state, 'manual')

    def test_digest_covers_risk(self):
        plan = self.submit()
        plan.policy_snapshot['risk'] = 'low'
        self.assertNotEqual(plan.digest, _digest(plan))
        plan.save(update_fields=['policy_snapshot'])
        with self.assertRaisesRegex(WorkflowConflict, 'integrity'):
            self.move(plan, 'approve')

    @override_settings(OPSHUB_WORKFLOW_POLICY='{}')
    def test_read_only_without_inventory(self):
        self.owner.groups.clear()
        self.reviewer.groups.clear()
        plan = self.submit('review_evidence')
        self.assertEqual(plan.policy_snapshot['risk'], 'low')
        self.assertEqual(self.move(self.move(plan, 'approve'), 'start').state, 'manual')

    def test_old_change_cannot_be_grandfathered(self):
        plan = self.submit()
        plan.policy_snapshot = {}
        plan.digest = _digest(plan)
        plan.save(update_fields=['policy_snapshot', 'digest'])
        with self.assertRaisesRegex(WorkflowConflict, 'Replan'):
            self.move(plan, 'approve')

    def test_legacy_review_cannot_start(self):
        plan = self.submit()
        plan.schema_version, plan.action_snapshot, plan.policy_snapshot = 1, [], {}
        plan.digest = _digest(plan)
        plan.save()
        plan = self.move(plan, 'approve')
        with self.assertRaisesRegex(WorkflowConflict, 'Legacy'):
            self.move(plan, 'start')
