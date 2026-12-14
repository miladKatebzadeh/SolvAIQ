"""Race two independent reviewers on the same PostgreSQL plan."""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.incidents.models import Incident
from .models import DiagnosticJob, RemediationPlan
from .test_workflow import give
from .workflow import incident_scope, propose, transition, WorkflowConflict


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row locks')
@override_settings(OPSHUB_DJANGO_UI_ENABLED=True, OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True)
class WorkflowRaceTests(TransactionTestCase):
    def test_concurrent_approval_records_exactly_one_transition(self):
        env = patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': ''})
        env.start()
        self.addCleanup(env.stop)
        users = get_user_model().objects
        owner = give(users.create_user('race-owner', is_staff=True),
            'add_diagnosticjob', 'add_remediationplan', 'change_incident')
        reviewers = [give(users.create_user(f'reviewer-{i}', is_staff=True), 'review_remediationplan') for i in range(2)]
        now = timezone.now()
        incident = Incident.objects.create(fingerprint='race-test', source='docker', resource='api',
            title='Test', first_seen=now, last_seen=now)
        job = DiagnosticJob.objects.create(owner=owner, incident=incident, question='Review',
            status='complete', finished_at=now, result={'engine_status':'ok', 'evidence':['test'],
                'review_scope':incident_scope(incident)})
        plan = propose(owner, job.pk, steps='Review', rollback='Stop', verification='Confirm',
            actions=[{ 'kind': 'review_evidence', 'parameters': {}, 'rationale': 'Review observed failure', 'evidence_index': 0 }])
        barrier = Barrier(2)
        def attempt(pk):
            try:
                actor = get_user_model().objects.get(pk=pk)
                barrier.wait(timeout=10)
                transition(actor, plan.pk, action='approve', expected_state='proposed',
                    expected_digest=plan.digest, note='Reviewed')
                return 'approved'
            except WorkflowConflict:
                return 'conflict'
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(attempt, user.pk) for user in reviewers]
            outcomes = [future.result(timeout=20) for future in futures]
        self.assertCountEqual(outcomes, ['approved', 'conflict'])
        self.assertEqual(plan.events.filter(to_state='approved').count(), 1)
        self.assertEqual(RemediationPlan.objects.get(pk=plan.pk).state, 'approved')
