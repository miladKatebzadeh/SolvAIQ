"""Explicit single-use inspection; commit claim before read-only provider I/O."""
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from apps.audit.models import AuditEvent
from .models import RemediationPreflight, RemediationRehearsal
from . import remediation_rehearsal as rehearsal, remediation_provider as provider
from .workflow import WorkflowConflict

FRESHNESS=timedelta(seconds=60)
RECEIPT={'schema_version':1,'status':'simulated','kind':'restart_container',
    'execution_authorized':False,'provider_called':False,'target_verified':False,
    'recovery_verified':False}


def available():
    return rehearsal.available() and settings.OPSHUB_REMEDIATION_PREFLIGHT_ENABLED


def _context(plan,now):
    if not available():
        raise PermissionDenied
    approval,approver,target,_=rehearsal._validated(plan,now)
    owner=rehearsal._fresh_user(plan.owner_id)
    if owner is None or not owner.has_perm('dashboard.run_remediationpreflight'):
        raise PermissionDenied
    row=RemediationRehearsal.objects.filter(plan=plan).first()
    if (row is None or row.plan_digest!=plan.digest or row.approval_id!=approval.pk
            or row.reviewer_id!=approver.pk or row.target!=target
            or row.simulated_at is None or not row.created_at<=row.simulated_at<=now<row.expires_at
            or row.result!=RECEIPT
            or not rehearsal._equal(row.revision,rehearsal._grant_revision(
                plan,approval,target,row.expires_at))):
        raise WorkflowConflict('A current completed rehearsal is required.')
    try:
        ep=provider.endpoint()
    except provider.ProviderError as exc:
        raise WorkflowConflict(str(exc)) from None
    revision=rehearsal._hash({'version':1,'mode':'read_only_inspection','rehearsal':row.pk,
        'rehearsal_revision':row.revision,'target':target,'endpoint':ep.url,'ca_file':ep.ca_file})
    return row,approver,target,ep,revision


def panel(plan,actor):
    if not available() or not actor.is_authenticated:
        return None
    now=timezone.now()
    try:
        row,approver,target,ep,revision=_context(plan,now)
    except (PermissionDenied,WorkflowConflict):
        return None
    if actor.pk not in (plan.owner_id,approver.pk):
        return None
    attempt=RemediationPreflight.objects.filter(rehearsal=row).first()
    if attempt is None:
        return {'status':'not_started','can_inspect':actor.pk==plan.owner_id,'revision':revision}
    fresh=(attempt.status=='matched' and attempt.revision==revision
        and attempt.finished_at is not None and attempt.started_at<=attempt.finished_at<=now<attempt.expires_at)
    return {'status':'matched' if fresh else 'stale' if attempt.status=='matched' else attempt.status,
        'expires_at':attempt.expires_at,'observation':attempt.observation if fresh else None,
        'can_inspect':False}


def _audit(plan,actor,action,status):
    AuditEvent.objects.create(actor=actor,action=action,resource_type='remediation_preflight',
        resource_id=str(plan.pk),payload={'plan_digest':plan.digest,'status':status,
            'execution_authorized':False})


def run(actor,plan_id,expected_revision):
    if not available() or not actor.is_authenticated:
        raise PermissionDenied
    # No DB lock held across provider I/O. An interrupted process leaves a
    # consumed started receipt, never retried automatically.
    with transaction.atomic(durable=True):
        plan=rehearsal._locked(plan_id)
        if actor.pk!=plan.owner_id:
            raise PermissionDenied
        now=timezone.now()
        row,approver,target,ep,revision=_context(plan,now)
        if not rehearsal._equal(expected_revision,revision):
            raise WorkflowConflict('Preflight target or configuration changed. Refresh.')
        if RemediationPreflight.objects.filter(rehearsal=row).exists():
            raise WorkflowConflict('This rehearsal already consumed its inspection attempt.')
        attempt=RemediationPreflight.objects.create(rehearsal=row,revision=revision,
            started_at=now,expires_at=min(row.expires_at,plan.expires_at,now+FRESHNESS))
        owner=rehearsal._fresh_user(plan.owner_id)
        _audit(plan,owner.get_username()[:160],'remediation_preflight_started','started')
        actor_name=owner.get_username()[:160]
    try:
        observation=provider.inspect(ep,target)
        status='matched'
    except provider.ProviderError:
        observation={}
        status='unavailable'
    with transaction.atomic(durable=True):
        plan=rehearsal._locked(plan_id)
        attempt=RemediationPreflight.objects.select_for_update().get(pk=attempt.pk)
        now=timezone.now()
        if attempt.status!='started':
            raise WorkflowConflict('Inspection attempt already closed.')
        try:
            latest,_,_,_,current_revision=_context(plan,now)
            if (latest.pk!=attempt.rehearsal_id or current_revision!=attempt.revision
                    or now<attempt.started_at or now>=attempt.expires_at):
                raise WorkflowConflict('Inspection scope expired or changed.')
        except (PermissionDenied,WorkflowConflict):
            observation={}
            status='invalidated'
        attempt.status=status
        attempt.observation=observation
        attempt.finished_at=now
        attempt.save(update_fields=['status','observation','finished_at'])
        _audit(plan,actor_name,'remediation_preflight_finished',status)
    return attempt
