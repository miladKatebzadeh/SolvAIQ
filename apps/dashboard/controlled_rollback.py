"""Typed, transactional restore for one explicitly enabled local configuration key.

No Docker/Jenkins calls, arbitrary commands, AI action grants or automatic rollback.
"""
from datetime import timedelta
import re

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.mcp.models import SystemSetting
from .models import ControlledConfigChange
from . import remediation_stop as stop, remediation_rehearsal as binding
from .workflow import WorkflowConflict, enabled

KEY = 'tool_timeout'
TTL = timedelta(minutes=5)
RESTORE_WINDOW = timedelta(hours=24)


def available():
    return (enabled() and settings.OPSHUB_CONFIG_ROLLBACK_ENABLED
            and settings.OPSHUB_CONFIG_ROLLBACK_ENVIRONMENT in ('development', 'staging')
            and connection.vendor == 'postgresql')


def _actor(actor, perm):
    fresh = binding._fresh_user(actor.pk) if actor.is_authenticated else None
    if fresh is None or not fresh.has_perm('dashboard.' + perm):
        raise PermissionDenied
    if perm == 'run_configrollback' and not fresh.has_perm('mcp.change_systemsetting'):
        raise PermissionDenied
    return fresh


def _value(value):
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]{0,2}', value) or not 5 <= int(value) <= 180:
        raise WorkflowConflict('Tool timeout must be a canonical integer from 5 to 180 seconds.')
    return value


def _revision(row):
    return binding._hash({'snapshot': row.snapshot, 'state': row.state,
        'owner': row.owner_id, 'approver': row.approver_id,
        'rollback_approver': row.rollback_approver_id, 'verifier': row.verifier_id,
        'version': row.expected_version, 'epoch': str(row.epoch),
        'expires': row.expires_at.isoformat()})


def _audit(row, actor, event):
    AuditEvent.objects.create(actor=actor.get_username()[:160], action='config_' + event,
        resource_type='controlled_config_change', resource_id=str(row.pk),
        payload={'key': KEY, 'state': row.state, 'revision': row.revision,
                 'external_execution_authorized': False})


def _save(row, actor, event):
    row.revision = _revision(row)
    row.save()
    _audit(row, actor, event)


def _epoch():
    epoch = stop.active_epoch(lock=True)
    if epoch is None:
        raise WorkflowConflict('Secure remediation is stopped.')
    return epoch


def _setting():
    setting = SystemSetting.objects.select_for_update().filter(key=KEY).first()
    if setting is None:
        raise WorkflowConflict('An explicit persisted tool timeout is required.')
    _value(setting.value)
    return setting


def _matches(row, setting, value):
    if (row.snapshot.get('key') != KEY or row.snapshot.get('setting_id') != setting.pk
            or row.snapshot.get('environment') != settings.OPSHUB_CONFIG_ROLLBACK_ENVIRONMENT
            or setting.revision != row.expected_version or setting.value != value):
        raise WorkflowConflict('Configuration drift detected. No change or restore performed.')


@transaction.atomic
def propose(actor, expected_value, expected_version, new_value):
    if not available():
        raise PermissionDenied
    actor = _actor(actor, 'run_configrollback')
    epoch = _epoch()
    setting = _setting()
    old, new = _value(expected_value), _value(new_value)
    if type(expected_version) is not int or setting.revision != expected_version or setting.value != old or old == new:
        raise WorkflowConflict('Configuration changed or proposed value is unchanged.')
    row = ControlledConfigChange(owner=actor, snapshot={'key': KEY, 'setting_id': setting.pk,
        'before': old, 'after': new, 'initial_version': setting.revision,
        'environment': settings.OPSHUB_CONFIG_ROLLBACK_ENVIRONMENT},
        epoch=epoch, expected_version=setting.revision, expires_at=timezone.now() + TTL)
    _save(row, actor, 'proposed')
    return row


@transaction.atomic
def advance(actor, case_id, action, expected_revision):
    if not available():
        raise PermissionDenied
    permissions = {'approve': 'review_configrollback', 'apply': 'run_configrollback',
        'request_restore': 'run_configrollback', 'approve_restore': 'review_configrollback',
        'restore': 'run_configrollback', 'verify': 'verify_configrollback'}
    if action not in permissions:
        raise WorkflowConflict('Unsupported configuration operation.')
    actor = _actor(actor, permissions[action])
    # Same lock order as secure dispatch; verification is read-only and may run while stopped.
    epoch = None if action == 'verify' else _epoch()
    row = ControlledConfigChange.objects.select_for_update().filter(pk=case_id).first()
    if row is None:
        raise PermissionDenied
    if (not binding._equal(expected_revision, row.revision)
            or not binding._equal(row.revision, _revision(row))):
        raise WorkflowConflict('Configuration case changed. Refresh.')
    expected = {'approve': 'proposed', 'apply': 'approved', 'request_restore': 'applied',
        'approve_restore': 'restore_requested', 'restore': 'restore_approved', 'verify': 'restored'}
    now = timezone.now()
    if row.state != expected[action] or now >= row.expires_at:
        raise WorkflowConflict('Current unexpired case stage required.')
    if action not in ('request_restore', 'verify') and str(row.epoch) != epoch:
        raise WorkflowConflict('Emergency stop epoch changed. Grant is invalid.')
    if action in ('apply', 'request_restore', 'restore') and actor.pk != row.owner_id:
        raise PermissionDenied
    if action in ('approve', 'approve_restore') and actor.pk == row.owner_id:
        raise PermissionDenied
    if action == 'verify' and actor.pk in (row.owner_id, row.approver_id, row.rollback_approver_id):
        raise PermissionDenied
    setting = _setting()
    before, after = _value(row.snapshot['before']), _value(row.snapshot['after'])
    _matches(row, setting, before if action in ('approve', 'apply', 'verify') else after)
    # Recheck approval roles immediately before a write; no permission-cache reuse.
    if action in ('apply', 'restore'):
        approver_id = row.approver_id if action == 'apply' else row.rollback_approver_id
        approver = binding._fresh_user(approver_id)
        if approver is None or approver.pk == actor.pk or not approver.has_perm('dashboard.review_configrollback'):
            raise PermissionDenied
        updated = SystemSetting.objects.filter(pk=setting.pk, key=KEY, revision=setting.revision,
            value=setting.value).update(value=after if action == 'apply' else before,
                revision=setting.revision + 1)
        if updated != 1:
            raise WorkflowConflict('Configuration changed concurrently.')
        setting.refresh_from_db()
        if (setting.revision != row.expected_version + 1
                or setting.value != (after if action == 'apply' else before)):
            raise WorkflowConflict('Configuration readback failed.')
        row.expected_version = setting.revision
    if action == 'approve':
        row.approver, row.state = actor, 'approved'
    elif action == 'apply':
        row.state, row.expires_at = 'applied', now + RESTORE_WINDOW
    elif action == 'request_restore':
        row.epoch, row.state = epoch, 'restore_requested'
        row.expires_at = min(row.expires_at, now + TTL)
    elif action == 'approve_restore':
        row.rollback_approver, row.state = actor, 'restore_approved'
    elif action == 'restore':
        row.state, row.expires_at = 'restored', now + RESTORE_WINDOW
    else:
        row.verifier, row.state = actor, 'verified'
    _save(row, actor, action)
    return row


def visible(actor):
    rows = ControlledConfigChange.objects.none()
    if not available() or not actor.is_authenticated or not actor.is_staff or not actor.is_active:
        return rows
    if actor.has_perm('dashboard.review_configrollback') or actor.has_perm('dashboard.verify_configrollback'):
        return ControlledConfigChange.objects.all()
    if actor.has_perms(['dashboard.run_configrollback', 'mcp.change_systemsetting']):
        return ControlledConfigChange.objects.filter(owner=actor)
    return rows


def actions(row, actor):
    if timezone.now() >= row.expires_at:
        return []
    if row.owner_id == actor.pk and actor.has_perms(['dashboard.run_configrollback', 'mcp.change_systemsetting']):
        return {'approved': ['apply'], 'applied': ['request_restore'], 'restore_approved': ['restore']}.get(row.state, [])
    if row.owner_id != actor.pk and actor.has_perm('dashboard.review_configrollback'):
        result = {'proposed': ['approve'], 'restore_requested': ['approve_restore']}.get(row.state, [])
        if result:
            return result
    if (row.state == 'restored' and actor.pk not in (row.owner_id, row.approver_id, row.rollback_approver_id)
            and actor.has_perm('dashboard.verify_configrollback')):
        return ['verify']
    return []
