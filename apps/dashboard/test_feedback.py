import os
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.incidents.models import Incident
from .feedback import guidance
from .models import DiagnosticJob, PlanEvent, RemediationPlan
from .workflow import WorkflowConflict, incident_scope, propose, transition


def candidate(kind='review_evidence', minutes=None):
    return dict(kind=kind, parameters={'window_minutes': minutes} if minutes else {},
        rationale='Check the observations')


@override_settings(OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True, OPSHUB_DJANGO_UI_ENABLED=True,
    OPSHUB_RECOVERY_VERIFICATION_ENABLED=False, OPSHUB_AGENTIC_FEEDBACK_ENABLED=True,
    OPSHUB_WORKFLOW_POLICY='{}')
class FeedbackTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': '', 'OPSHUB_DISABLE_LAYA': '1'})
        env.start()
        self.addCleanup(env.stop)
        users = get_user_model().objects
        self.owner = users.create_user('owner', is_staff=True)
        self.owner.user_permissions.add(*Permission.objects.filter(codename__in=[
            'add_diagnosticjob', 'add_remediationplan', 'change_incident', 'verify_remediationplan']))
        self.peer = users.create_user('peer', is_staff=True)
        self.peer.user_permissions.add(*Permission.objects.filter(codename__in=[
            'review_remediationplan', 'verify_remediationplan']))
        now = timezone.now()
        self.incident = Incident.objects.create(fingerprint='feedback', source='docker', resource='api',
            title='Failure', first_seen=now, last_seen=now)
        self.items = [candidate(), candidate('inspect_container'), candidate('observe_metrics', 15)]

    def job(self, owner=None):
        return DiagnosticJob.objects.create(owner=owner or self.owner, incident=self.incident,
            question='Investigate', status='complete', finished_at=timezone.now(),
            result={'engine_status': 'ok', 'evidence': ['Private evidence'],
                'review_scope': incident_scope(self.incident), 'action_candidates': self.items})

    def submit(self, *items):
        return propose(self.owner, self.job().pk, steps='Private instructions', rollback='Stop',
            verification='Confirm', actions=[dict(item, evidence_index=0) for item in items])

    def move(self, plan, action, rating='', actor=None):
        return transition(actor or self.peer, plan.pk, action=action, expected_state=plan.state,
            expected_digest=plan.digest, note='Private verification note', ai_rating=rating)

    def verify(self, plan, result, rating=''):
        plan = self.move(plan, 'approve')
        plan = self.move(plan, 'start', actor=self.owner)
        plan = self.move(plan, 'report', actor=self.owner)
        return self.move(plan, result, rating)

    def test_rank_and_separate_repeated_failures(self):
        for _ in range(2):
            self.verify(self.submit(self.items[0]), 'fail', 'unhelpful')
        self.verify(self.submit(self.items[1]), 'pass', 'helpful')
        job = self.job()
        data = guidance(job, self.owner)
        self.assertEqual([r['kind'] for r in data['candidates']], ['inspect_container', 'observe_metrics'])
        self.assertEqual(data['cautions'][0]['failed'], 2)
        self.assertEqual(data['totals'], dict(plans=3, suggested=9, selected=3, helpful=1, unhelpful=2))
        self.assertNotIn('Private', str(data))
        self.assertEqual(job.result['action_candidates'], self.items)
        self.assertEqual(data['candidates'][0]['confirmed'], 0)

    def test_rating_is_independent_of_outcome_and_preserved(self):
        plan = self.submit(candidate())
        DiagnosticJob.objects.filter(pk=plan.job_id).update(result={})
        self.verify(plan, 'fail', 'helpful')
        data = guidance(self.job(), self.owner)
        self.assertEqual(data['totals']['helpful'], 1)
        self.assertEqual(data['candidates'][-1]['failed'], 1)
        self.assertEqual(PlanEvent.objects.filter(ai_rating='helpful').count(), 1)

    def test_no_credit_for_bundle_or_other_window(self):
        self.verify(self.submit(*self.items[:2]), 'pass')
        self.verify(self.submit(candidate('observe_metrics', 10)), 'pass')
        data = guidance(self.job(), self.owner)
        self.assertEqual(data['totals']['selected'], 2)
        self.assertEqual([r['passed'] for r in data['candidates']], [0, 0, 0])

    def test_rating_requires_independent_verification(self):
        plan = self.submit(candidate())
        with self.assertRaises(WorkflowConflict):
            self.move(plan, 'approve', 'helpful')
        with self.assertRaises(WorkflowConflict):
            self.move(plan, 'fail', 'bogus')
        with self.assertRaises(PermissionDenied):
            self.move(plan, 'pass', 'helpful', self.owner)
        self.move(plan, 'reject')
        self.assertFalse(guidance(self.job(), self.owner)['recent'])

    def test_owner_scope_and_disabled_mode(self):
        self.verify(self.submit(candidate()), 'pass')
        other = get_user_model().objects.create_user('other', is_staff=True)
        other.user_permissions.set(self.owner.user_permissions.all())
        self.assertIsNone(guidance(self.job(), other))
        self.assertFalse(guidance(self.job(other), other)['recent'])
        with self.settings(OPSHUB_AGENTIC_FEEDBACK_ENABLED=False):
            self.assertIsNone(guidance(self.job(), self.owner))
            self.assertNotIn('action_candidates', self.submit(candidate()).report_snapshot)

    def test_changed_policy_and_digest_excluded(self):
        plan = self.verify(self.submit(candidate()), 'pass')
        with self.settings(OPSHUB_WORKFLOW_POLICY='{"docker":{"api":{"environment":"production"}}}'):
            self.assertFalse(guidance(self.job(), self.owner)['recent'])
        RemediationPlan.objects.filter(pk=plan.pk).update(steps='Changed')
        self.assertFalse(guidance(self.job(), self.owner)['recent'])

    def test_stale_history_and_stale_job(self):
        self.verify(self.submit(candidate()), 'pass')
        PlanEvent.objects.update(created_at=timezone.now()-timedelta(days=91))
        job = self.job()
        self.assertFalse(guidance(job, self.owner)['recent'])
        job.incident.occurrence_count += 1
        self.assertIsNone(guidance(job, self.owner))

    def test_untrusted_model_fields_and_snapshot_tampering(self):
        self.items = [dict(candidate(), target='bad')]
        plan = self.submit(candidate())
        self.assertEqual(plan.report_snapshot['action_candidates'], [])
        plan.report_snapshot['action_candidates'] = [candidate()]
        plan.save(update_fields=['report_snapshot'])
        with self.assertRaisesRegex(WorkflowConflict, 'integrity'):
            self.move(plan, 'approve')

    def test_verification_form_and_advisory_panels(self):
        from django.urls import reverse
        plan = self.move(self.submit(candidate()), 'approve')
        plan = self.move(plan, 'start', actor=self.owner)
        plan = self.move(plan, 'report', actor=self.owner)
        self.client.force_login(self.peer)
        detail = reverse('dashboard:plan_detail', args=[plan.pk])
        self.assertContains(self.client.get(detail), 'name="ai_rating"')
        response = self.client.post(reverse('dashboard:plan_transition', args=[plan.pk]), {
            'action': 'pass', 'expected_digest': plan.digest, 'expected_state': plan.state,
            'confirm': 'on', 'note': 'Reviewed', 'ai_rating': 'helpful'})
        self.assertEqual(response.status_code, 302)
        self.assertContains(self.client.get(detail), 'AI candidates: helpful')
        self.client.force_login(self.owner)
        job = self.job()
        for route in ('diagnostic_detail', 'plan_create'):
            page = self.client.get(reverse('dashboard:' + route, args=[job.pk]))
            self.assertContains(page, '1 helpful')
            self.assertContains(page, 'Recent verified plans')
