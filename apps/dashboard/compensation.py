"""Human evidence workflow for irreversible restart; not execution authorization."""
from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from apps.audit.models import AuditEvent
from .models import CompensationCase, RecoveryEscalation, RemediationDispatch
from . import remediation_rehearsal as binding
from .workflow import enabled, proposer, verifier, _digest, WorkflowConflict

TTL = timedelta(hours=1)


def _revision(row):
    return binding._hash({'snapshot': row.snapshot, 'proposal': row.proposal, 'state': row.state,
        'requested_by': row.requested_by_id, 'approved_by': row.approved_by_id,
        'reviewed_by': row.reviewed_by_id, 'expires_at': row.expires_at.isoformat(),
        'report': row.report, 'review_note': row.review_note})


def _text(note):
    if not isinstance(note, str) or not note.strip() or len(note.strip()) > 2000:
        raise WorkflowConflict('Provide bounded manual evidence or reason.')
    return note.strip()


def _save(row, actor, action):
    row.revision = _revision(row)
    row.save()
    AuditEvent.objects.create(actor=actor.get_username()[:160], action='compensation_' + action,
        resource_type='compensation_case', resource_id=str(row.pk),
        payload={'revision': row.revision, 'state': row.state, 'execution_authorized': False,
                 'rollback_verified': False, 'fence_released': False})


def _context(plan_id, actor):
    if not enabled() or not actor.is_authenticated:
        raise PermissionDenied
    plan = binding._locked(plan_id)
    fresh = binding._fresh_user(actor.pk)
    if fresh is None:
        raise PermissionDenied
    dispatch = RemediationDispatch.objects.select_for_update().filter(plan=plan, claimed_at__isnull=False).first()
    escalation = RecoveryEscalation.objects.select_for_update().filter(dispatch=dispatch).first() if dispatch else None
    if escalation is None or escalation.reviewed_at is None or escalation.reviewed_by_id is None:
        raise WorkflowConflict('Independent failure handoff acknowledgement required.')
    if (not binding._equal(plan.digest, _digest(plan))
            or not binding._equal(escalation.revision, binding._hash({'reason': escalation.reason, 'snapshot': escalation.snapshot}))
            or escalation.snapshot.get('plan_digest') != plan.digest
            or escalation.snapshot.get('request_id') != str(dispatch.request_id)
            or escalation.snapshot.get('container_id') != dispatch.container_id
            or escalation.snapshot.get('resource') != dispatch.resource):
        raise WorkflowConflict('Failure snapshot integrity changed.')
    return plan, dispatch, escalation, fresh


@transaction.atomic
def propose(actor, plan_id, expected_revision, note):
    plan, dispatch, escalation, actor = _context(plan_id, actor)
    if actor.pk != plan.owner_id or not proposer(actor) or not actor.has_perm('dashboard.add_compensationcase'):
        raise PermissionDenied
    if (not binding._equal(expected_revision, escalation.revision)
            or CompensationCase.objects.filter(escalation=escalation).exists()):
        raise WorkflowConflict('Current unconsumed handoff required.')
    row = CompensationCase(escalation=escalation, requested_by=actor, proposal=_text(note),
        snapshot={'version': 1, 'plan_digest': plan.digest, 'escalation_revision': escalation.revision,
                  'request_id': str(dispatch.request_id), 'resource': dispatch.resource,
                  'container_id': dispatch.container_id, 'execution_authorized': False},
        expires_at=timezone.now() + TTL)
    _save(row, actor, 'proposed')
    return row


@transaction.atomic
def advance(actor, plan_id, action, expected_revision, note):
    plan, dispatch, escalation, actor = _context(plan_id, actor)
    row = CompensationCase.objects.select_for_update().filter(escalation=escalation).first()
    if (row is None or not binding._equal(expected_revision, row.revision)
            or not binding._equal(row.revision, _revision(row))
            or row.snapshot.get('escalation_revision') != escalation.revision):
        raise WorkflowConflict('Current compensation revision required.')
    now = timezone.now()
    if action in ('approve', 'reject'):
        if not verifier(actor) or not actor.has_perm('dashboard.review_compensationcase') or actor.pk in (plan.owner_id, dispatch.reviewer_id):
            raise PermissionDenied
        if row.state != 'proposed' or now >= row.expires_at:
            raise WorkflowConflict('Current proposed case required.')
        row.approved_by = actor
        row.state = 'approved' if action == 'approve' else 'rejected'
        row.review_note = _text(note)
        row.expires_at = now + TTL
    elif action == 'report':
        if actor.pk != plan.owner_id or not proposer(actor) or not actor.has_perm('dashboard.add_compensationcase'):
            raise PermissionDenied
        if row.state != 'approved' or now >= row.expires_at:
            raise WorkflowConflict('Current approved evidence handoff required.')
        approver = binding._fresh_user(row.approved_by_id)
        if approver is None or not verifier(approver) or not approver.has_perm('dashboard.review_compensationcase'):
            raise PermissionDenied
        row.report = _text(note)
        row.state, row.expires_at = 'reported', now + TTL
    elif action in ('review', 'dispute'):
        if (not verifier(actor) or not actor.has_perm('dashboard.verify_compensationcase')
                or actor.pk in (plan.owner_id, dispatch.reviewer_id, row.approved_by_id)):
            raise PermissionDenied
        if row.state != 'reported' or now >= row.expires_at:
            raise WorkflowConflict('Current reported evidence required.')
        row.reviewed_by = actor
        row.review_note += '\nFinal evidence review: ' + _text(note)
        row.state = 'manual_reviewed' if action == 'review' else 'disputed'
    else:
        raise WorkflowConflict('Unsupported compensation operation.')
    _save(row, actor, action)
    return row


def panel(plan, actor):
    if not enabled():
        return None
    escalation = RecoveryEscalation.objects.filter(dispatch__plan=plan, reviewed_at__isnull=False).select_related('dispatch').first()
    if escalation is None:
        return None
    owner = plan.owner_id == actor.pk and proposer(actor) and actor.has_perm('dashboard.add_compensationcase')
    row = CompensationCase.objects.filter(escalation=escalation).first()
    if row is None:
        return {'revision': escalation.revision, 'actions': ['propose'] if owner else [], 'state': 'not_proposed'}
    options = []
    independent = actor.pk not in (plan.owner_id, escalation.dispatch.reviewer_id) and verifier(actor)
    if timezone.now() < row.expires_at:
        if row.state == 'proposed' and independent and actor.has_perm('dashboard.review_compensationcase'):
            options = ['approve', 'reject']
        elif row.state == 'approved' and owner:
            options = ['report']
        elif row.state == 'reported' and independent and actor.pk != row.approved_by_id and actor.has_perm('dashboard.verify_compensationcase'):
            options = ['review', 'dispute']
    return {'revision': row.revision, 'state': row.state, 'proposal': row.proposal,
            'report': row.report, 'review_note': row.review_note, 'actions': options}
