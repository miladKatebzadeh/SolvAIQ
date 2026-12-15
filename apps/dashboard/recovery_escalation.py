"""Controlled failure handoff for irreversible restart; never executes a rollback."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.incidents.models import Incident
from .models import RecoveryCheck, RecoveryEscalation, RemediationDispatch, RemediationPlan
from . import remediation_rehearsal as rehearsal
from .workflow import WorkflowConflict, enabled, verifier, S

CLAIM_GRACE = timedelta(minutes=2)
TERMINAL = ('expired', 'recurred', 'invalid')


def _reason(plan, dispatch, check, now):
    if dispatch.claimed_at is None:
        return None
    if dispatch.status == 'unknown':
        return 'unknown_outcome'
    if plan.state == S.CANCELLED:
        return 'cancelled_after_claim'
    if dispatch.status == 'claimed' and dispatch.expires_at + CLAIM_GRACE <= now:
        return 'unresolved_claim'
    if plan.state == S.FAILED:
        return 'verification_failed'
    if dispatch.status == 'acknowledged' and plan.state == S.VERIFY:
        if check is None:
            return 'missing_recovery_check'
        if check.status in TERMINAL:
            return 'recovery_' + check.status
    return None


def _snapshot(plan, dispatch, check):
    return {'version': 1, 'request_id': str(dispatch.request_id),
        'plan_id': plan.pk, 'plan_digest': plan.digest, 'plan_state': plan.state,
        'resource': dispatch.resource, 'container_id': dispatch.container_id,
        'dispatch_status': dispatch.status, 'claimed_at': dispatch.claimed_at.isoformat(),
        'recovery_status': check.status if check else None,
        'recovery_checked_at': check.checked_at.isoformat() if check else None,
        'rollback_supported': False, 'execution_authorized': False}


def _audit(row, actor, action):
    AuditEvent.objects.create(actor=actor.get_username()[:160] if actor else 'system',
        action=action, resource_type='recovery_escalation', resource_id=str(row.pk),
        payload={'request_id': row.snapshot['request_id'], 'reason': row.reason,
            'revision': row.revision, 'execution_authorized': False})


def _ensure_locked(plan, dispatch, now):
    """Caller holds incident and plan locks. A case is never deleted or reopened."""
    existing = RecoveryEscalation.objects.filter(dispatch=dispatch).first()
    if existing:
        return existing, False
    check = RecoveryCheck.objects.filter(plan=plan).first()
    reason = _reason(plan, dispatch, check, now)
    if not reason:
        return None, False
    snapshot = _snapshot(plan, dispatch, check)
    row = RecoveryEscalation.objects.create(dispatch=dispatch, reason=reason,
        snapshot=snapshot, revision=rehearsal._hash({'reason': reason, 'snapshot': snapshot}))
    _audit(row, None, 'recovery_escalation_created')
    return row, True


def sweep(limit=100):
    """Bounded, repeatable DB-only failure discovery. Does not depend on live-enable flags."""
    if not enabled():
        return 0
    now = timezone.now()
    candidates = RemediationDispatch.objects.filter(claimed_at__isnull=False, escalation__isnull=True).filter(
        Q(status='unknown') | Q(status='claimed', expires_at__lte=now - CLAIM_GRACE)
        | Q(plan__state__in=[S.CANCELLED, S.FAILED])
        | (Q(status='acknowledged', plan__state=S.VERIFY)
           & (Q(plan__recovery__isnull=True) | Q(plan__recovery__status__in=TERMINAL))))
    ids = list(candidates.order_by('claimed_at', 'pk').values_list('plan_id', 'plan__incident_id')[:limit])
    count = 0
    for plan_id, incident_id in ids:
        with transaction.atomic():
            incident = Incident.objects.select_for_update().get(pk=incident_id)
            plan = RemediationPlan.objects.select_for_update().get(pk=plan_id, incident=incident)
            dispatch = RemediationDispatch.objects.select_for_update().get(plan=plan)
            _, created = _ensure_locked(plan, dispatch, timezone.now())
            count += int(created)
    return count


def _allowed(actor, plan, dispatch):
    return (verifier(actor) and actor.has_perm('dashboard.review_recoveryescalation')
            and actor.pk not in (plan.owner_id, dispatch.reviewer_id))


def panel(plan, actor):
    if not enabled():
        return None
    row = RecoveryEscalation.objects.filter(dispatch__plan=plan).select_related('dispatch').first()
    if row is None:
        return None
    return {'reason': row.reason, 'snapshot': row.snapshot, 'revision': row.revision,
        'reviewed_at': row.reviewed_at, 'can_review': row.reviewed_at is None and _allowed(actor, plan, row.dispatch)}


@transaction.atomic
def acknowledge(actor, plan_id, expected_revision, note):
    if not enabled() or not actor.is_authenticated:
        raise PermissionDenied
    plan = rehearsal._locked(plan_id)
    dispatch = RemediationDispatch.objects.select_for_update().filter(plan=plan, claimed_at__isnull=False).first()
    fresh = get_user_model().objects.filter(pk=actor.pk, is_active=True, is_staff=True).first()
    if dispatch is None or fresh is None or not _allowed(fresh, plan, dispatch):
        raise PermissionDenied
    row = RecoveryEscalation.objects.select_for_update().filter(dispatch=dispatch).first()
    if (row is None or row.reviewed_at is not None or row.reviewed_by_id is not None
            or not rehearsal._equal(expected_revision, row.revision)
            or not rehearsal._equal(row.revision, rehearsal._hash({'reason': row.reason, 'snapshot': row.snapshot}))):
        raise WorkflowConflict('A current unacknowledged failure snapshot is required.')
    if not isinstance(note, str) or not note.strip() or len(note.strip()) > 2000:
        raise WorkflowConflict('Provide a bounded manual follow-up note.')
    row.reviewed_at = timezone.now()
    row.reviewed_by = fresh
    row.review_note = note.strip()
    row.save(update_fields=['reviewed_at', 'reviewed_by', 'review_note'])
    _audit(row, fresh, 'recovery_escalation_acknowledged')
    return row
