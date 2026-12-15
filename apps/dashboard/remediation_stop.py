"""Persistent global secure-dispatch interlock. No provider calls or automatic resume."""
import uuid
from datetime import timedelta
from secrets import compare_digest

from django.conf import settings

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from apps.audit.models import AuditEvent
from .models import RemediationDispatch, RemediationStopControl
from .workflow import WorkflowConflict, enabled, staff

RESUME_TTL = timedelta(minutes=5)


def current(*, lock=False):
    rows = RemediationStopControl.objects
    if lock:
        rows = rows.select_for_update()
    return rows.filter(pk=1).first()


def active_epoch(*, lock=False):
    row = current(lock=lock)
    return str(row.epoch) if row and not row.stopped and row.resume_requested_by_id is None else None


def _pending_fresh(row, now):
    return bool(row and row.resume_requested_by_id and row.resume_requested_at
                and row.resume_requested_at <= now < row.resume_requested_at + RESUME_TTL)


def token():
    value = settings.OPSHUB_REMEDIATION_STOP_READ_TOKEN
    if (not isinstance(value, str) or not 32 <= len(value) <= 4096
            or not all(33 <= ord(c) <= 126 for c in value)
            or value in (settings.OPSHUB_REMEDIATION_GATEWAY_TOKEN,
                         settings.OPSHUB_REMEDIATION_PREFLIGHT_TOKEN)):
        return None
    return value


def gateway_epoch(auth):
    secret = token()
    if (not secret or not isinstance(auth, str) or len(auth) > 4103
            or not compare_digest(auth.encode('utf-8'), ('Bearer ' + secret).encode('ascii'))):
        raise PermissionDenied
    if (not enabled() or connection.vendor != 'postgresql'
            or not settings.OPSHUB_REMEDIATION_EXECUTION_ENABLED
            or not settings.OPSHUB_REMEDIATION_PREFLIGHT_ENABLED
            or not settings.OPSHUB_REMEDIATION_REHEARSAL_ENABLED
            or not settings.OPSHUB_RECOVERY_VERIFICATION_ENABLED):
        return None
    try:
        return active_epoch()
    except DatabaseError:
        return None


def _authorized(actor, permission):
    return actor is not None and staff(actor) and actor.has_perm('dashboard.' + permission)


def panel(actor):
    row = current()
    pending = _pending_fresh(row, timezone.now())
    can_stop = _authorized(actor, 'stop_remediation')
    can_resume = _authorized(actor, 'resume_remediation')
    return {'stopped': active_epoch() is None, 'epoch': str(row.epoch) if row else '',
            'pending': pending,
            'can_stop': bool(row and can_stop),
            'can_request': bool(row and row.stopped and not pending and can_stop),
            'can_resume': bool(row and row.stopped and pending
                               and row.resume_requested_by_id != actor.pk and can_resume)}


@transaction.atomic
def change(actor, action, expected_epoch, note):
    if not actor.is_authenticated:
        raise PermissionDenied
    fresh = get_user_model().objects.filter(pk=actor.pk, is_active=True, is_staff=True).first()
    if action not in ('stop', 'request_resume', 'resume'):
        raise WorkflowConflict('Unknown interlock operation.')
    if not _authorized(fresh, 'resume_remediation' if action == 'resume' else 'stop_remediation'):
        raise PermissionDenied
    if not isinstance(note, str) or not note.strip() or len(note.strip()) > 2000:
        raise WorkflowConflict('Provide a bounded reason.')
    row = current(lock=True)
    if row is None:
        raise WorkflowConflict('Stop control unavailable; dispatch remains blocked.')
    # Stop is always allowed even from a stale page. Resume is revision-bound.
    if action != 'stop' and expected_epoch != str(row.epoch):
        raise WorkflowConflict('Interlock changed. Refresh.')
    now = timezone.now()
    revoked = 0
    if action == 'stop':
        row.stopped = True
        row.resume_requested_by = None
        row.resume_requested_at = None
        revoked = RemediationDispatch.objects.filter(status='ready', claimed_at__isnull=True).update(
            status='revoked', finished_at=timezone.now())
    elif action == 'request_resume':
        if not row.stopped or _pending_fresh(row, now):
            raise WorkflowConflict('Only a stopped interlock without a pending request can request resume.')
        row.resume_requested_by = fresh
        row.resume_requested_at = now
    else:
        if not row.stopped or not row.resume_requested_by_id or row.resume_requested_by_id == fresh.pk:
            raise PermissionDenied
        if not _pending_fresh(row, now):
            raise WorkflowConflict('Resume request expired. Submit a fresh request.')
        requester = get_user_model().objects.filter(pk=row.resume_requested_by_id, is_active=True, is_staff=True).first()
        if not _authorized(requester, 'stop_remediation'):
            raise PermissionDenied
        row.stopped = False
        row.resume_requested_by = None
        row.resume_requested_at = None
    row.epoch = uuid.uuid4()
    row.save(update_fields=['stopped', 'resume_requested_by', 'resume_requested_at', 'epoch'])
    AuditEvent.objects.create(actor=fresh.get_username()[:160], action='secure_remediation_' + action,
        resource_type='remediation_stop', resource_id='1',
        payload={'epoch': str(row.epoch), 'stopped': row.stopped, 'revoked': revoked,
                 'reason': note.strip(), 'gateway_confirmed': False})
    return row
