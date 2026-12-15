"""Fail-closed authorization rehearsal. Deliberately no provider adapter.

This module never imports a provider, legacy executor, subprocess, or network
client. Consuming a grant writes a simulation receipt only.
"""
from datetime import timedelta
import hashlib
import json
import re
from secrets import compare_digest

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.incidents.models import Incident
from .models import RemediationPlan, RemediationRehearsal
from .workflow import (enabled, proposer, reviewer, eligible, effective_state,
    current_policy, _digest, WorkflowConflict)

TTL=timedelta(minutes=5)
HEX=re.compile(r'[a-f0-9]{64}\Z')
S=RemediationPlan.State


def available():
    return enabled() and settings.OPSHUB_REMEDIATION_REHEARSAL_ENABLED


def _hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=True,
        separators=(',',':'),allow_nan=False).encode()).hexdigest()


def _equal(value,expected):
    return isinstance(value,str) and HEX.fullmatch(value) and compare_digest(value,expected)


def _unique(pairs):
    result={}
    for k,v in pairs:
        if k in result:
            raise ValueError
        result[k]=v
    return result


def _target(plan):
    """Static deployment-owned mapping only, never inferred from model text."""
    raw=settings.OPSHUB_REMEDIATION_REHEARSAL_TARGETS
    try:
        if not isinstance(raw,str) or len(raw.encode())>65536:
            raise ValueError
        inventory=json.loads(raw,object_pairs_hook=_unique)
        if not isinstance(inventory,dict) or set(inventory)!={'docker'}:
            raise ValueError
        entries=inventory['docker']
        if not isinstance(entries,dict) or not 1<=len(entries)<=100:
            raise ValueError
        for name,entry in entries.items():
            if (not isinstance(name,str) or not 1<=len(name)<=255 or name!=name.strip()
                    or any(ord(c)<32 or ord(c)==127 for c in name)
                    or not isinstance(entry,dict) or set(entry)!={'environment','container_id'}
                    or entry['environment'] not in ('development','staging')
                    or not isinstance(entry['container_id'],str) or not HEX.fullmatch(entry['container_id'])):
                raise ValueError
        if len({v['container_id'] for v in entries.values()})!=len(entries):
            raise ValueError
        entry=entries[plan.scope['resource']]
        if entry['environment']!=plan.policy_snapshot['environment']:
            raise ValueError
    except (ValueError,TypeError,KeyError,RecursionError):
        raise WorkflowConflict('Exact non-production rehearsal target is unavailable.') from None
    return {'source':'docker','resource':plan.scope['resource'],'kind':'restart_container',
        'environment':entry['environment'],'container_id':entry['container_id']}


def _fresh_user(user_id):
    return get_user_model().objects.filter(pk=user_id,is_active=True,is_staff=True).first()


def _owner_allowed(user):
    return user is not None and proposer(user) and user.has_perm('dashboard.run_remediationrehearsal')


def _reviewer_allowed(user):
    return user is not None and reviewer(user) and user.has_perm('dashboard.review_remediationrehearsal')


def _locked(plan_id):
    incident_id=RemediationPlan.objects.filter(pk=plan_id).values_list('incident_id',flat=True).first()
    if incident_id is None:
        raise PermissionDenied
    incident=Incident.objects.select_for_update().get(pk=incident_id)
    plan=RemediationPlan.objects.select_for_update().get(pk=plan_id)
    plan.incident=incident
    return plan


def _validated(plan, now):
    if not available():
        raise PermissionDenied
    owner=_fresh_user(plan.owner_id)
    if not _owner_allowed(owner):
        raise PermissionDenied
    if (effective_state(plan,now)!=S.APPROVED or plan.schema_version!=2
            or not _equal(plan.digest,_digest(plan))
            or not isinstance(plan.scope,dict) or not isinstance(plan.policy_snapshot,dict)
            or not plan.policy_snapshot or plan.scope.get('source')!='docker'
            or not isinstance(plan.action_snapshot,list) or len(plan.action_snapshot)!=1
            or not isinstance(plan.action_snapshot[0],dict)
            or plan.action_snapshot[0].get('kind')!='restart_container'
            or plan.action_snapshot[0].get('parameters')!={}
            or plan.policy_snapshot.get('environment') not in ('development','staging')
            or plan.policy_snapshot.get('blast_radius')!=1):
        raise WorkflowConflict('A current approved single non-production restart plan is required.')
    job=plan.job
    if job.owner_id!=plan.owner_id or job.incident_id!=plan.incident_id:
        raise WorkflowConflict('Current incident analysis is unavailable.')
    job.incident=plan.incident
    if not eligible(job,now):
        raise WorkflowConflict('Current incident analysis is unavailable.')
    approvals=list(plan.events.filter(from_state=S.PROPOSED,to_state=S.APPROVED).order_by('pk')[:2])
    if len(approvals)!=1:
        raise WorkflowConflict('Exactly one independent manual approval is required.')
    approval=approvals[0]
    # Numeric Django user IDs; never accept an actor supplied by the browser.
    if (approval.digest!=plan.digest or not approval.actor_id_snapshot.isascii()
            or not approval.actor_id_snapshot.isdecimal() or len(approval.actor_id_snapshot)>19
            or not 1<=int(approval.actor_id_snapshot)<2**63
            or not plan.created_at<=approval.created_at<=now):
        raise WorkflowConflict('Manual approval identity is invalid.')
    approver=_fresh_user(int(approval.actor_id_snapshot))
    if not _reviewer_allowed(approver) or approver.pk==owner.pk:
        raise PermissionDenied
    if current_policy(plan,owner)['reasons']:
        raise WorkflowConflict('Current workflow policy does not permit this rehearsal.')
    target=_target(plan)
    revision=_hash({'version':1,'mode':'simulation_only','plan':plan.pk,
        'plan_digest':plan.digest,'approval':approval.pk,'reviewer':str(approver.pk),
        'target':target})
    return approval,approver,target,revision


def _grant_revision(plan,approval,target,expires):
    return _hash({'version':1,'mode':'simulation_only','plan':plan.pk,'plan_digest':plan.digest,
        'approval':approval.pk,'reviewer':approval.actor_id_snapshot,'target':target,
        'expires':expires.isoformat()})


def panel(plan,actor):
    if not available() or not actor.is_authenticated:
        return None
    row=RemediationRehearsal.objects.filter(plan=plan).first()
    if row and actor.pk not in (plan.owner_id,row.reviewer_id):
        return None
    try:
        approval,approver,target,revision=_validated(plan,timezone.now())
    except (PermissionDenied,WorkflowConflict):
        if row and actor.pk in (plan.owner_id,row.reviewer_id):
            return {'status':'simulated' if row.simulated_at else 'unavailable'}
        return None
    if actor.pk not in (plan.owner_id,approver.pk):
        return None
    if row is None:
        return {'status':'not_granted','target':target,'revision':revision,
            'can_grant':actor.pk==approver.pk}
    valid=(row.plan_digest==plan.digest and row.approval_id==approval.pk
        and row.reviewer_id==approver.pk and row.target==target
        and _equal(row.revision,_grant_revision(plan,approval,target,row.expires_at))
        and timezone.now()<row.expires_at and not row.result)
    return {'status':'simulated' if row.simulated_at else 'ready' if valid else 'unavailable',
        'target':target,'revision':row.revision,'expires_at':row.expires_at,
        'can_run':valid and row.simulated_at is None and actor.pk==plan.owner_id}


def _audit(plan,actor,action):
    AuditEvent.objects.create(actor=actor.get_username()[:160],action=action,
        resource_type='remediation_rehearsal',resource_id=str(plan.pk),
        payload={'plan_digest':plan.digest,'mode':'simulation_only','execution_authorized':False})


@transaction.atomic
def grant(actor,plan_id,expected_revision):
    if not available() or not actor.is_authenticated:
        raise PermissionDenied
    plan=_locked(plan_id)
    now=timezone.now()
    approval,approver,target,revision=_validated(plan,now)
    if actor.pk!=approver.pk:
        raise PermissionDenied
    if not _equal(expected_revision,revision):
        raise WorkflowConflict('Rehearsal target or plan changed. Refresh before granting.')
    if RemediationRehearsal.objects.filter(plan=plan).exists():
        raise WorkflowConflict('A rehearsal grant already exists for this plan.')
    expires=min(plan.expires_at,now+TTL)
    row=RemediationRehearsal.objects.create(plan=plan,approval=approval,reviewer=approver,
        plan_digest=plan.digest,target=target,revision=_grant_revision(plan,approval,target,expires),
        expires_at=expires)
    _audit(plan,approver,'remediation_rehearsal_granted')
    return row


@transaction.atomic
def simulate(actor,plan_id,expected_revision):
    if not available() or not actor.is_authenticated:
        raise PermissionDenied
    plan=_locked(plan_id)
    if actor.pk!=plan.owner_id:
        raise PermissionDenied
    now=timezone.now()
    approval,approver,target,_=_validated(plan,now)
    row=RemediationRehearsal.objects.select_for_update().filter(plan=plan).first()
    if (row is None or row.simulated_at is not None or row.result or row.expires_at<=now
            or row.plan_digest!=plan.digest or row.approval_id!=approval.pk
            or row.reviewer_id!=approver.pk or row.target!=target
            or not _equal(expected_revision,row.revision)
            or not _equal(row.revision,_grant_revision(plan,approval,target,row.expires_at))):
        raise WorkflowConflict('A current unused matching simulation grant is required.')
    # This is the entire executor for this increment. No provider calls,
    # shell commands, external dispatch, plan transitions or recovery claims.
    row.result={'schema_version':1,'status':'simulated','kind':'restart_container',
        'execution_authorized':False,'provider_called':False,'target_verified':False,
        'recovery_verified':False}
    row.simulated_at=now
    row.save(update_fields=['result','simulated_at'])
    _audit(plan,_fresh_user(plan.owner_id),'remediation_rehearsal_simulated')
    return row
