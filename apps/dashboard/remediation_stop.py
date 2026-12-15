"""Persistent stop/resume authorization; no execution grant or provider mutation."""
import uuid
from datetime import timedelta
from secrets import compare_digest

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from apps.audit.models import AuditEvent
from .models import RemediationStop
from .workflow import WorkflowConflict, enabled, staff

RESUME_TTL = timedelta(minutes=5)


def state(lock=False):
    try:
        qs = RemediationStop.objects
        if lock:
            qs = qs.select_for_update()
        return qs.filter(pk=1).first()
    except DatabaseError:
        if lock:
            raise
        return None


def epoch(lock=False):
    row = state(lock)
    return str(row.epoch) if row is not None and not row.stopped else None


def token():
    value = settings.OPSHUB_REMEDIATION_STOP_READ_TOKEN
    if (not isinstance(value, str) or not 32 <= len(value) <= 4096
            or not all(33 <= ord(c) <= 126 for c in value)
            or value in (settings.OPSHUB_REMEDIATION_GATEWAY_TOKEN, settings.OPSHUB_REMEDIATION_PREFLIGHT_TOKEN)):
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
    return epoch()


def fresh(pk):
    return get_user_model().objects.filter(pk=pk, is_active=True, is_staff=True).first()


def permitted(actor, permission):
    return actor is not None and staff(actor) and actor.has_perm('dashboard.' + permission)


def panel(actor):
    row = state()
    return {'stopped': row is None or row.stopped, 'missing': row is None,
        'epoch': str(row.epoch) if row else '',
        'requested_at': row.resume_requested_at if row else None,
        'can_stop': permitted(actor, 'stop_remediation'),
        'can_resume': permitted(actor, 'resume_remediation'),
        'can_approve': bool(row and row.resume_requested_by_id and row.resume_requested_by_id != actor.pk
            and permitted(actor, 'resume_remediation'))}


@transaction.atomic
def change(actor, action, expected_epoch, note):
    if not enabled() or not actor.is_authenticated:
        raise PermissionDenied
    if action not in ('stop', 'request_resume', 'approve_resume'):
        raise WorkflowConflict('Unknown stop control action.')
    row = state(lock=True)
    if row is None:
        raise WorkflowConflict('Stop control unavailable; live dispatch remains blocked.')
    user = fresh(actor.pk)
    permission = 'stop_remediation' if action == 'stop' else 'resume_remediation'
    if not permitted(user, permission):
        raise PermissionDenied
    if not isinstance(note, str) or not note.strip() or len(note.strip()) > 1000:
        raise WorkflowConflict('Provide a bounded reason.')
    now = timezone.now()
    if action == 'stop':
        # Emergency stop is not rejected for a stale browser epoch.
        row.stopped = True
        row.resume_requested_by = None
        row.resume_requested_at = None
    else:
        if not row.stopped or str(row.epoch) != expected_epoch:
            raise WorkflowConflict('Stop state changed. Refresh.')
        if action == 'request_resume':
            row.resume_requested_by = user
            row.resume_requested_at = now
        else:
            requester = fresh(row.resume_requested_by_id)
            if (not permitted(requester, 'resume_remediation') or requester.pk == user.pk
                    or row.resume_requested_at is None
                    or not row.resume_requested_at <= now < row.resume_requested_at + RESUME_TTL):
                raise WorkflowConflict('A fresh independent resume request is required.')
            row.stopped = False
            row.resume_requested_by = None
            row.resume_requested_at = None
    row.epoch = uuid.uuid4()
    row.save()
    AuditEvent.objects.create(actor=user.get_username()[:160], action='remediation_' + action,
        resource_type='remediation_stop', resource_id='1',
        payload={'stopped': row.stopped, 'epoch': str(row.epoch), 'reason': note.strip(),
            'execution_authorized': False})
    return row
