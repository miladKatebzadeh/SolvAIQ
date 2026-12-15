"""Independent short-lived live grant, durable claim and one gateway submission."""
from datetime import timedelta
import re

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction, IntegrityError
from django.db.models import Q
from django.utils import timezone

from apps.audit.models import AuditEvent
from .models import RemediationDispatch, RemediationPreflight, IsolatedRun
from . import remediation_rehearsal as rehearsal, remediation_preflight as preflight
from . import remediation_gateway as gateway
from . import recovery, remediation_stop, healing_policy
from .remediation_provider import ProviderError
from .workflow import WorkflowConflict, _move, _record, S

TTL=timedelta(seconds=30)


def available():
    return (preflight.available() and settings.OPSHUB_REMEDIATION_EXECUTION_ENABLED
        and settings.OPSHUB_RECOVERY_VERIFICATION_ENABLED and connection.vendor=='postgresql')


def _context(plan,now):
    if not available():
        raise PermissionDenied
    epoch=remediation_stop.active_epoch()
    if epoch is None:
        raise WorkflowConflict('Secure remediation is stopped.')
    row,approver,target,inspection_ep,revision=preflight._context(plan,now)
    owner=rehearsal._fresh_user(plan.owner_id)
    if (owner is None or not owner.has_perm('dashboard.run_remediationdispatch')
            or not approver.has_perm('dashboard.review_remediationdispatch')):
        raise PermissionDenied
    if IsolatedRun.objects.filter(plan=plan,status='running').exists():
        raise WorkflowConflict('An isolated check is still running.')
    check=RemediationPreflight.objects.filter(rehearsal=row).first()
    if (check is None or check.status!='matched' or check.revision!=revision
            or check.finished_at is None or not row.simulated_at<=check.started_at<=check.finished_at<=now<check.expires_at
            or check.expires_at>min(row.expires_at,plan.expires_at,check.started_at+preflight.FRESHNESS)):
        raise WorkflowConflict('A fresh matched inspection is required.')
    obs=check.observation
    if (not isinstance(obs,dict) or set(obs)!={'status','running','restart_count','health','started_at',
            'identity_matched','environment_label_matched','opt_in_label_matched','execution_authorized'}
            or any(obs[key] is not True for key in ('identity_matched','environment_label_matched','opt_in_label_matched'))
            or obs['execution_authorized'] is not False
            or type(obs['running']) is not bool or obs['status'] not in ('running','exited')
            or obs['running']!=(obs['status']=='running')
            or type(obs['restart_count']) is not int or not 0<=obs['restart_count']<2**31
            or obs['health'] not in (None,'starting','healthy','unhealthy')
            or not isinstance(obs['started_at'],str)
            or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z',obs['started_at'])):
        raise WorkflowConflict('Inspection projection is unavailable or outdated.')
    # Initial scope: exited or explicitly unhealthy only; never restart a healthy
    # running container solely on the strength of an AI suggestion.
    if obs['status']=='running' and obs['health']!='unhealthy':
        raise WorkflowConflict('Only exited or explicitly unhealthy targets are eligible.')
    try:
        ep=gateway.endpoint()
    except ProviderError as exc:
        raise WorkflowConflict(str(exc)) from None
    if ep.url==inspection_ep.url or ep.token==inspection_ep.token:
        raise WorkflowConflict('A separate dedicated gateway origin and credential are required.')
    binding={'version':2,'epoch':epoch,'mode':'live_restart','plan':plan.pk,'digest':plan.digest,
        'preflight':check.pk,'preflight_revision':check.revision,'observation':obs,
        'preflight_expires':check.expires_at.isoformat(),'target':target,
        'reviewer':str(approver.pk),'gateway':ep.url,'gateway_ca':ep.ca_file}
    if settings.OPSHUB_HEALING_POLICY_ENABLED:
        binding['healing_policy_revision']=healing_policy.require(plan,obs,now)
    return check,approver,owner,target,ep,binding


def _revision(binding,row):
    return rehearsal._hash({'binding':binding,'request_id':str(row.request_id),
        'expires_at':row.expires_at.isoformat()})


def _fenced(target):
    return RemediationDispatch.objects.filter(claimed_at__isnull=False).filter(
        Q(resource=target['resource'])|Q(container_id=target['container_id'])).exists()


def panel(plan,actor):
    if not actor.is_authenticated:
        return None
    row=RemediationDispatch.objects.filter(plan=plan).first()
    if row and actor.pk in (plan.owner_id,row.reviewer_id) and row.claimed_at:
        return {'status':row.status,'request_id':str(row.request_id),'claimed':True}
    if not available():
        return None
    try:
        check,approver,owner,target,ep,binding=_context(plan,timezone.now())
    except (PermissionDenied,WorkflowConflict):
        return None
    if actor.pk not in (owner.pk,approver.pk):
        return None
    if row is None:
        return {'status':'fenced' if _fenced(target) else 'not_granted','target':target,
            'observation':check.observation,'revision':rehearsal._hash(binding),
            'can_grant':actor.pk==approver.pk and not _fenced(target)}
    valid=(row.status=='ready' and row.claimed_at is None and row.preflight_id==check.pk
        and row.reviewer_id==approver.pk and row.resource==target['resource']
        and row.container_id==target['container_id'] and timezone.now()<row.expires_at
        and rehearsal._equal(row.revision,_revision(binding,row)) and not _fenced(target))
    return {'status':'ready' if valid else 'unavailable','target':target,
        'observation':check.observation,'request_id':str(row.request_id),'expires_at':row.expires_at,
        'revision':row.revision,'can_dispatch':valid and actor.pk==owner.pk}


def _audit(plan,actor,action,row):
    AuditEvent.objects.create(actor=actor.get_username()[:160],action=action,
        resource_type='remediation_dispatch',resource_id=str(plan.pk),
        payload={'request_id':str(row.request_id),'plan_digest':plan.digest,'status':row.status,
            'recovery_verified':False})


@transaction.atomic
def grant(actor,plan_id,expected_revision):
    if not available() or not actor.is_authenticated:
        raise PermissionDenied
    if remediation_stop.active_epoch(lock=True) is None:
        raise WorkflowConflict('Secure remediation is stopped.')
    plan=rehearsal._locked(plan_id)
    now=timezone.now()
    check,approver,owner,target,ep,binding=_context(plan,now)
    if actor.pk!=approver.pk:
        raise PermissionDenied
    if not rehearsal._equal(expected_revision,rehearsal._hash(binding)):
        raise WorkflowConflict('Live approval scope changed. Refresh.')
    if _fenced(target) or RemediationDispatch.objects.filter(plan=plan).exists():
        raise WorkflowConflict('A prior live grant or consumed target fence exists.')
    row=RemediationDispatch(plan=plan,preflight=check,reviewer=approver,
        resource=target['resource'],container_id=target['container_id'],
        expires_at=min(check.expires_at,now+TTL))
    row.revision=_revision(binding,row)
    row.save()
    _audit(plan,approver,'remediation_live_granted',row)
    return row


def dispatch(actor,plan_id,expected_revision):
    if not available() or not actor.is_authenticated:
        raise PermissionDenied
    try:
        with transaction.atomic(durable=True):
            if remediation_stop.active_epoch(lock=True) is None:
                raise WorkflowConflict('Secure remediation is stopped.')
            plan=rehearsal._locked(plan_id)
            if actor.pk!=plan.owner_id:
                raise PermissionDenied
            now=timezone.now()
            check,approver,owner,target,ep,binding=_context(plan,now)
            row=RemediationDispatch.objects.select_for_update().filter(plan=plan).first()
            if (row is None or row.status!='ready' or row.claimed_at is not None or row.finished_at is not None
                    or row.preflight_id!=check.pk or row.reviewer_id!=approver.pk
                    or row.resource!=target['resource'] or row.container_id!=target['container_id']
                    or not row.created_at<=now<row.expires_at<=check.expires_at
                    or not rehearsal._equal(expected_revision,row.revision)
                    or not rehearsal._equal(row.revision,_revision(binding,row))
                    or _fenced(target)):
                raise WorkflowConflict('A current unused independent live grant is required.')
            row.status='claimed'
            row.claimed_at=now
            row.save(update_fields=['status','claimed_at'])
            # Prevent the existing manual start path from issuing another grant
            # for this plan. This transition is not an execution or recovery claim.
            _move(plan,S.MANUAL,owner,'Live restart request claimed; provider outcome not yet known.')
            _audit(plan,owner,'remediation_live_claimed',row)
            envelope={'version':2,'epoch':binding['epoch'],'request_id':str(row.request_id),'target':target,
                'expected_observation':check.observation,'expires_at':row.expires_at.isoformat()}
    except IntegrityError:
        raise WorkflowConflict('A concurrent or previous target claim prevents dispatch.') from None
    # Claim was committed. No automatic retry after any failure or process loss.
    # The gateway must atomically enforce its own deadline, idempotency, stop
    # control and live target preconditions before attempting the restart.
    outcome='unknown'
    if (available() and timezone.now()<row.expires_at
            and remediation_stop.active_epoch()==envelope['epoch']):
        outcome=gateway.submit(ep,envelope)
    with transaction.atomic(durable=True):
        plan=rehearsal._locked(plan_id)
        row=RemediationDispatch.objects.select_for_update().get(pk=row.pk)
        if row.status!='claimed':
            raise WorkflowConflict('Dispatch claim changed.')
        row.status='acknowledged' if outcome=='acknowledged' else 'unknown'
        row.finished_at=timezone.now()
        row.save(update_fields=['status','finished_at'])
        _audit(plan,owner,'remediation_live_finished',row)
        _record(plan,owner,plan.state,'Gateway outcome: '+row.status+'. No recovery verified.')
        # Enrollment and receipt commit together; never resurrect a cancelled plan.
        # Acknowledgement starts observation only, not a successful verification.
        if row.status=='acknowledged' and plan.state==S.MANUAL:
            event=_move(plan,S.VERIFY,None,'Gateway acknowledged; automatic recovery observation enrolled.')
            recovery.enroll(plan,event)
    return row
