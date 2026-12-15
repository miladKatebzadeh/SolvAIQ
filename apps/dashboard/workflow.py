"""Transactional human-reviewed workflow; optional isolated read-only checks."""
import hashlib
import json
import os
from datetime import timedelta
from secrets import compare_digest

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.mcp.action_schema import ActionError, bind_actions
from apps.incidents.models import Incident
from .workflow_policy import assess, decision
from . import feedback, isolated_checks, recovery
from .models import DiagnosticJob, IsolatedRun, PlanEvent, RecoveryCheck, RemediationPlan

S = RemediationPlan.State
ACTIVE = (S.PROPOSED, S.APPROVED, S.MANUAL, S.VERIFY)
REVIEW_TTL = timedelta(hours=1)
APPROVAL_TTL = timedelta(minutes=30)
REPORT_TTL = timedelta(hours=1)


class WorkflowConflict(ValueError):
    pass


def enabled():
    return settings.OPSHUB_CONTROLLED_WORKFLOW_ENABLED and settings.OPSHUB_DJANGO_UI_ENABLED and not os.getenv('OPSHUB_WORKSPACE_ID')


def incident_scope(incident):
    # last_seen advances on every healthy collection; occurrence identity is stable.
    return {'incident_id': incident.pk, 'fingerprint': incident.fingerprint,
        'source': incident.source, 'resource': incident.resource, 'severity': incident.severity,
        'occurrences': incident.occurrence_count, 'occurrence_key': incident.last_occurrence_key}


def staff(user):
    return user.is_authenticated and user.is_active and user.is_staff


def proposer(user):
    return staff(user) and user.has_perms(['dashboard.add_diagnosticjob', 'dashboard.add_remediationplan',
        'incidents.change_incident'])


def reviewer(user):
    return staff(user) and user.has_perm('dashboard.review_remediationplan')


def verifier(user):
    return staff(user) and user.has_perm('dashboard.verify_remediationplan')


def visible(user):
    rows = RemediationPlan.objects.none()
    if not enabled() or not staff(user):
        return rows
    if reviewer(user) or verifier(user):
        return RemediationPlan.objects.all()
    if proposer(user):
        return RemediationPlan.objects.filter(owner=user)
    return rows


def _digest(plan):
    data = {'job': plan.job_id, 'incident': plan.incident_id, 'owner': plan.owner_id,
        'scope': plan.scope, 'report': plan.report_snapshot, 'steps': plan.steps,
        'rollback': plan.rollback, 'verification': plan.verification}
    if plan.schema_version != 1:
        data.update(schema_version=plan.schema_version, actions=plan.action_snapshot)
    if plan.policy_snapshot:
        data.update(policy=plan.policy_snapshot)
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False,
        separators=(',', ':')).encode()).hexdigest()


def _record(plan, actor, previous, note, *, ai_rating=''):
    username = actor.get_username() if actor else 'system'
    event = PlanEvent.objects.create(plan=plan, ai_rating=ai_rating, actor=username[:160],
        actor_id_snapshot=str(actor.pk) if actor else '', from_state=previous,
        to_state=plan.state, note=note, digest=plan.digest)
    # Keep detailed notes/evidence out of the legacy general audit API.
    AuditEvent.objects.create(actor=username[:160], action='workflow_transition',
        resource_type='remediation_plan', resource_id=str(plan.pk),
        payload={'from': previous, 'to': plan.state, 'digest': plan.digest})
    return event


def _move(plan, state, actor, note, expires=None, *, ai_rating=''):
    previous = plan.state
    plan.state, plan.expires_at = state, expires
    plan.save(update_fields=['state', 'expires_at', 'updated_at'])
    return _record(plan, actor, previous, note, ai_rating=ai_rating)


def _scope_valid(plan, incident):
    return incident.status != Incident.Status.RESOLVED and plan.scope == incident_scope(incident)


def effective_state(plan, now=None):
    now = now or timezone.now()
    if plan.state in (S.PROPOSED, S.APPROVED):
        if plan.expires_at is None or plan.expires_at <= now:
            return S.EXPIRED
        if not _scope_valid(plan, plan.incident):
            return S.INVALIDATED
    return plan.state


def _expire_or_invalidate(plan, incident, now):
    if plan.state not in (S.PROPOSED, S.APPROVED):
        return False
    if plan.expires_at is None or plan.expires_at <= now:
        _move(plan, S.EXPIRED, None, 'Review or approval window ended.')
        return True
    if not _scope_valid(plan, incident):
        _move(plan, S.INVALIDATED, None, 'Incident resolved or occurrence identity changed.')
        return True
    return False


def _required(value, maximum):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise WorkflowConflict('Provide nonempty bounded text for all required fields.')
    return value.strip()


def eligible(job, now=None):
    now = now or timezone.now()
    report = job.result if isinstance(job.result, dict) else {}
    return (job.status == DiagnosticJob.Status.COMPLETE and job.incident_id is not None
        and job.finished_at is not None and now - REPORT_TTL <= job.finished_at <= now
        and report.get('engine_status') == 'ok' and isinstance(report.get('evidence'), list)
        and any(isinstance(item, str) and item.strip() for item in report['evidence'])
        and report.get('review_scope') == incident_scope(job.incident)
        and job.incident.status != Incident.Status.RESOLVED
        and not (isinstance(job.incident.metadata, dict) and job.incident.metadata.get('ml_advisory') is True)
        and not job.incident.ml_signals.exists())


@transaction.atomic
def propose(actor, job_id, *, steps, rollback, verification, actions):
    if not enabled() or not proposer(actor):
        raise PermissionDenied
    steps, rollback, verification = (_required(v, 4000) for v in (steps, rollback, verification))
    # Acquire incident lock before plan/job locks consistently across transitions.
    job = DiagnosticJob.objects.filter(pk=job_id, owner=actor).first()
    if job is None or job.incident_id is None:
        raise WorkflowConflict('A completed, incident-linked analysis owned by you is required.')
    incident = Incident.objects.select_for_update().get(pk=job.incident_id)
    job = DiagnosticJob.objects.select_for_update().get(pk=job.pk, owner=actor)
    job.incident = incident
    now = timezone.now()
    if not eligible(job, now):
        raise WorkflowConflict('Run a fresh successful incident analysis with evidence before proposing a plan.')
    if RemediationPlan.objects.filter(job=job).exists():
        raise WorkflowConflict('This analysis already has a plan. Run a fresh analysis to propose another.')
    for existing in RemediationPlan.objects.select_for_update().filter(incident=incident, state__in=ACTIVE):
        _expire_or_invalidate(existing, incident, now)
    if RemediationPlan.objects.filter(incident=incident, state__in=ACTIVE).exists():
        raise WorkflowConflict('An active plan already exists for this incident.')
    report = job.result
    try:
        snapshot = bind_actions(actions, incident_scope(incident), report.get('evidence'))
    except ActionError as exc:
        raise WorkflowConflict(str(exc)) from exc
    plan = RemediationPlan(job=job, incident=incident, owner=actor, scope=incident_scope(incident),
        report_snapshot={k: report.get(k) for k in ('title', 'summary', 'root_cause', 'evidence',
            'recommended_steps', 'verification_steps', 'engine_status', 'trace_id')},
        steps=steps, rollback=rollback, verification=verification, expires_at=now + REVIEW_TTL,
        schema_version=2, action_snapshot=snapshot)
    if settings.OPSHUB_AGENTIC_FEEDBACK_ENABLED:
        plan.report_snapshot['action_candidates'] = feedback.candidates(report, incident.source)
    plan.policy_snapshot = assess(plan)
    policy = decision(plan, actor)
    if policy['reasons']:
        raise WorkflowConflict(' '.join(policy['reasons']))
    plan.digest = _digest(plan)
    plan.save()
    _record(plan, actor, '', 'Human-authored plan submitted for review. No execution authorized.')
    return plan


def current_policy(plan, actor):
    users = get_user_model().objects
    owner = users.get(pk=plan.owner_id)
    approver = None
    if plan.state == S.APPROVED:
        approval = plan.events.filter(to_state=S.APPROVED, from_state=S.PROPOSED).last()
        if approval and approval.digest == plan.digest:
            approver = users.filter(pk=approval.actor_id_snapshot).first()
    elif actor.pk != owner.pk:
        approver = users.filter(pk=actor.pk).first()
    result = decision(plan, owner, approver)
    if not proposer(owner):
        result['reasons'].append('Plan owner is no longer authorized.')
    if plan.state == S.APPROVED or (plan.state == S.PROPOSED and actor.pk != owner.pk):
        if approver is None or not reviewer(approver) or approver.pk == owner.pk:
            result['reasons'].append('Independent reviewer authorization is required.')
    return result


def actions_for(plan, actor, *, policy=None):
    if not enabled() or not staff(actor):
        return []
    owner = plan.owner_id == actor.pk
    state = effective_state(plan)
    actions = []
    if state == S.PROPOSED and not owner and reviewer(actor):
        if not (policy or current_policy(plan, actor))['reasons']:
            actions.append(('approve', 'Approve for manual work'))
            if isolated_checks.supported(plan):
                actions.append(('approve_checks', 'Approve manual review and one isolated read-only run'))
        actions.append(('reject', 'Reject'))
    if state == S.APPROVED and owner and proposer(actor):
        if not (policy or current_policy(plan, actor))['reasons']:
            run = getattr(plan, 'isolated_run', None)
            if run and run.status == 'ready' and isolated_checks.supported(plan):
                actions.append(('run_checks', 'Run approved isolated checks once'))
            if not run or not _busy(run):
                actions.append(('start', 'Record start of manual work'))
    if state == S.MANUAL and owner and proposer(actor):
        # A live claim (even after feature disablement) is not a manual outcome.
        # Unknown or interrupted attempts require reconciliation before reporting.
        dispatch = getattr(plan, 'dispatch', None)
        if not dispatch or dispatch.claimed_at is None or (dispatch.status == 'acknowledged' and settings.OPSHUB_RECOVERY_VERIFICATION_ENABLED):
            actions += [('report', 'Submit manual outcome for verification')]
    if state == S.VERIFY and not owner and verifier(actor):
        check = getattr(plan, 'recovery', None)
        live_claim = recovery.live_recovery.claimed(plan)
        if (not check and not live_claim) or (check and check.status == 'recovered'):
            actions.append(('pass', 'Record verification passed'))
        actions.append(('fail', 'Record verification failed'))
    if state in ACTIVE and ((owner and proposer(actor)) or reviewer(actor)):
        actions += [('cancel', 'Cancel / abandon plan')]
    return actions


def transition(actor, plan_id, *, action, expected_state, expected_digest, note, ai_rating=''):
    if not enabled() or not staff(actor):
        raise PermissionDenied
    note = _required(note, 2000)
    if not isinstance(ai_rating, str) or (ai_rating and (action not in ('pass', 'fail') or ai_rating not in ('helpful', 'unhelpful')
            or not settings.OPSHUB_AGENTIC_FEEDBACK_ENABLED)):
        raise WorkflowConflict('Ratings are available only during independent verification.')
    if action == 'run_checks':
        return _run_checks(actor, plan_id, expected_state, expected_digest, note)
    changed = False
    blocked = None
    with transaction.atomic():
        initial = visible(actor).filter(pk=plan_id).first()
        if initial is None:
            raise PermissionDenied
        incident = Incident.objects.select_for_update().get(pk=initial.incident_id)
        plan = RemediationPlan.objects.select_for_update().get(pk=plan_id)
        plan.incident = incident
        # Authorization is checked independently of any browser-supplied role/state.
        owner = actor.pk == plan.owner_id
        if action in ('approve', 'approve_checks', 'reject') and (owner or not reviewer(actor)):
            raise PermissionDenied
        if action in ('start', 'report') and (not owner or not proposer(actor)):
            raise PermissionDenied
        if action in ('pass', 'fail') and (owner or not verifier(actor)):
            raise PermissionDenied
        if action == 'cancel' and not ((owner and proposer(actor)) or reviewer(actor)):
            raise PermissionDenied
        if action not in ('approve', 'approve_checks', 'reject', 'start', 'report', 'pass', 'fail', 'cancel'):
            raise WorkflowConflict('Unknown transition.')
        if plan.state != expected_state or not compare_digest(plan.digest, expected_digest or ''):
            raise WorkflowConflict('Plan changed. Refresh before taking action.')
        if not compare_digest(plan.digest, _digest(plan)):
            raise WorkflowConflict('Plan snapshot integrity check failed.')
        if plan.schema_version not in (1, 2) or (plan.schema_version == 1 and plan.action_snapshot):
            raise WorkflowConflict('Unsupported plan schema.')
        if ai_rating and not plan.report_snapshot.get('action_candidates'):
            raise WorkflowConflict('No recorded AI candidates to rate.')
        now = timezone.now()
        changed = _expire_or_invalidate(plan, incident, now)
        if not changed:
            policy = None
            if action in ('approve', 'approve_checks', 'start'):
                policy = current_policy(plan, actor)
                if policy['reasons']:
                    raise WorkflowConflict(' '.join(policy['reasons']))
            if action == 'pass' and plan.state == S.VERIFY:
                check = getattr(plan, 'recovery', None)
                if not check and recovery.live_recovery.claimed(plan):
                    blocked = 'Live dispatch requires independent recovery evidence.'
                if check:
                    _refresh_recovery(plan, check)
                    if check.status != 'recovered':
                        blocked = check.reason
            if not blocked:
                if action not in dict(actions_for(plan, actor, policy=policy)):
                    raise WorkflowConflict('Transition is not allowed from the current state.')
                states = {'approve': S.APPROVED, 'approve_checks': S.APPROVED, 'reject': S.REJECTED, 'start': S.MANUAL,
                    'report': S.VERIFY, 'pass': S.PASSED, 'fail': S.FAILED, 'cancel': S.CANCELLED}
                approval = states[action] == S.APPROVED
                event = _move(plan, states[action], actor, note, now + APPROVAL_TTL if approval else None,
                    ai_rating=ai_rating)
                if action == 'approve_checks':
                    IsolatedRun.objects.create(plan=plan, approval=event)
                if action == 'report' and settings.OPSHUB_RECOVERY_VERIFICATION_ENABLED:
                    recovery.enroll(plan, event)
    if blocked:
        raise WorkflowConflict(blocked)
    # Persist invalidation/expiry and its event before reporting the conflict.
    if changed:
        raise WorkflowConflict('Plan expired or the incident changed. Obtain a fresh analysis.')
    return plan


def expire_due(limit=100):
    """Materialize expired states in small transactions, never run operations."""
    if not enabled():
        return 0
    now = timezone.now()
    # A crashed request consumes the grant. Fence it under the same lock order.
    stale = IsolatedRun.objects.filter(status='running', started_at__lte=now - timedelta(seconds=30))
    for plan_id in list(stale.order_by('started_at').values_list('plan_id', flat=True)[:limit]):
        with transaction.atomic():
            plan, run = _locked_run(plan_id)
            if run and run.status == 'running' and not _busy(run):
                run.status, run.finished_at = 'aborted', timezone.now()
                run.save(update_fields=['status', 'finished_at'])
                _record(plan, None, plan.state, 'Interrupted isolated attempt closed without retry.')
    candidates = list(RemediationPlan.objects.filter(state__in=[S.PROPOSED, S.APPROVED])
        .filter(Q(expires_at__isnull=True) | Q(expires_at__lte=now))
        .order_by('expires_at', 'pk').values_list('pk', 'incident_id')[:limit])
    count = 0
    for pk, incident_id in candidates:
        with transaction.atomic():
            incident = Incident.objects.select_for_update().get(pk=incident_id)
            plan = RemediationPlan.objects.select_for_update().filter(pk=pk).first()
            if plan is not None and _expire_or_invalidate(plan, incident, timezone.now()):
                count += 1
    return count


def _busy(run):
    return run.status == 'running' and run.started_at + timedelta(seconds=30) > timezone.now()


def _locked_run(plan_id):
    incident_id = RemediationPlan.objects.values_list('incident_id', flat=True).get(pk=plan_id)
    incident = Incident.objects.select_for_update().get(pk=incident_id)
    plan = RemediationPlan.objects.select_for_update().get(pk=plan_id)
    plan.incident = incident
    run = IsolatedRun.objects.select_for_update().filter(plan=plan).first()
    return plan, run


def _authorized(plan, run, actor, digest):
    if (not enabled() or not run or plan.owner_id != actor.pk or effective_state(plan) != S.APPROVED
            or plan.digest != digest or _digest(plan) != digest or current_policy(plan, actor)['reasons']
            or not isolated_checks.supported(plan)):
        return False
    return plan.events.filter(to_state=S.APPROVED, from_state=S.PROPOSED).last() == run.approval


def _run_checks(actor, plan_id, state, digest, note):
    """Commit a single-use claim before spawning. Never replay an interrupted attempt."""
    with transaction.atomic(durable=True):
        plan, run = _locked_run(plan_id)
        if actor.pk != plan.owner_id:
            raise PermissionDenied
        if (state != S.APPROVED or not _authorized(plan, run, actor, digest)
                or run.status != 'ready' or run.results):
            raise WorkflowConflict('A current, unused isolated check approval is required.')
        run.status, run.started_at = 'running', timezone.now()
        run.save(update_fields=['status', 'started_at'])
        _record(plan, actor, plan.state, 'Isolated checks requested. ' + note)
    for index in range(len(plan.action_snapshot)):
        with transaction.atomic(durable=True):
            plan, run = _locked_run(plan_id)
            if run.status != 'running':
                raise WorkflowConflict('Attempt already closed.')
            if not _busy(run) or not _authorized(plan, run, actor, digest):
                run.status = 'aborted'
            else:
                result = isolated_checks.check(plan.action_snapshot[index])
                run.results.append(result)
                if result['status'] != 'complete':
                    run.status = result['status']
                elif index + 1 == len(plan.action_snapshot):
                    run.status = 'complete'
            if run.status != 'running':
                run.finished_at = timezone.now()
                _record(plan, actor, plan.state, 'Isolated checks: ' + run.status)
            run.save(update_fields=['results', 'status', 'finished_at'])
        if run.status != 'running':
            break
    return plan


def _refresh_recovery(plan, check):
    # The caller holds incident and plan locks, including on the final pass path.
    if recovery.refresh(check, plan, timezone.now(), incident_scope(plan.incident), _digest(plan)):
        _record(plan, None, plan.state, f'Recovery {check.status}. {check.reason}')


def verify_due(limit=100):
    """Rotate oldest assessments first. Enrolled plans stay gated if enrollment stops."""
    if not enabled():
        return 0
    due = RecoveryCheck.objects.filter(plan__state=S.VERIFY,
        checked_at__lte=timezone.now() - timedelta(seconds=30)).exclude(status__in=recovery.TERMINAL)
    candidates = list(due.order_by('checked_at', 'pk').values_list('plan_id', 'plan__incident_id')[:limit])
    count = 0
    for plan_id, incident_id in candidates:
        with transaction.atomic():
            incident = Incident.objects.select_for_update().get(pk=incident_id)
            plan = RemediationPlan.objects.select_for_update().get(pk=plan_id)
            if plan.state != S.VERIFY or plan.incident_id != incident_id:
                continue
            plan.incident = incident
            check = due.filter(plan_id=plan.pk).select_related('report').first()
            if check:
                _refresh_recovery(plan, check)
                count += 1
    return count
