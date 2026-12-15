"""Read-only, owner-scoped historical outcome retrieval from the workflow ledger.

No new stored memory, embeddings, raw report text or execution authority.
Only previously independently verified and telemetry-confirmed outcomes
for a different occurrence of the exact same incident fingerprint.
"""
from datetime import datetime, timedelta

from django.conf import settings
from django.db.models import F
from django.utils import timezone

from .models import DiagnosticJob, PlanEvent, RemediationPlan
from . import recovery
from .workflow_policy import assess

MAX_EVENTS = 50
MAX_CASES = 3
WINDOW = timedelta(days=90)
S = RemediationPlan.State


def _valid_samples(check, event):
    if not isinstance(check.samples, list) or len(check.samples) != 3:
        return False
    try:
        stamps = [datetime.fromisoformat(value) for value in check.samples]
        return (all(timezone.is_aware(stamp) for stamp in stamps)
            and check.report.created_at < stamps[0] < stamps[1] < stamps[2]
            <= check.checked_at <= event.created_at < check.deadline
            and event.created_at - stamps[-1] <= recovery.FRESH
            and stamps[-1] - stamps[0] >= recovery.STABILITY)
    except (TypeError, ValueError, OverflowError):
        return False


def _case(event, job, scope, now):
    from .workflow import _digest
    plan = event.plan
    past = plan.scope
    if (not isinstance(past, dict) or set(past) != set(scope)
            or any(past[k] != scope[k] for k in ('incident_id', 'fingerprint', 'source', 'resource', 'severity'))
            or type(past['occurrences']) is not int
            or not 1 <= past['occurrences'] < scope['occurrences']
            or plan.job.owner_id != job.owner_id or plan.job.incident_id != job.incident_id
            or plan.job.status != DiagnosticJob.Status.COMPLETE
            or not isinstance(plan.report_snapshot, dict)
            or plan.report_snapshot.get('engine_status') != 'ok'
            or not event.actor_id_snapshot or event.actor_id_snapshot == str(job.owner_id)
            or event.created_at >= job.created_at
            or _digest(plan) != plan.digest):
        return None
    # The existing policy and action snapshot validator must still agree.
    policy = assess(plan)
    if policy['reasons'] or policy != plan.policy_snapshot:
        return None
    check = getattr(plan, 'recovery', None)
    if check is None or check.status != 'recovered':
        return None
    report = check.report
    if (report.plan_id != plan.pk or report.from_state != S.MANUAL or report.to_state != S.VERIFY
            or report.actor_id_snapshot != str(job.owner_id) or report.digest != plan.digest
            or check.deadline != report.created_at + recovery.WINDOW
            or not _valid_samples(check, event)):
        return None
    # Require a matching independent approval and owner start, in order.
    approvals = list(plan.events.filter(from_state=S.PROPOSED,to_state=S.APPROVED,
        digest=plan.digest,created_at__lte=report.created_at).order_by('created_at','pk')[:2])
    starts = list(plan.events.filter(from_state=S.APPROVED,to_state=S.MANUAL,
        digest=plan.digest,actor_id_snapshot=str(job.owner_id),
        created_at__lte=report.created_at).order_by('created_at','pk')[:2])
    if (len(approvals)!=1 or len(starts)!=1 or not approvals[0].actor_id_snapshot
            or approvals[0].actor_id_snapshot == str(job.owner_id)
            or not plan.created_at <= approvals[0].created_at <= starts[0].created_at <= report.created_at
            or plan.events.filter(from_state=S.VERIFY,to_state=S.FAILED).exists()):
        return None
    # Never copy rationale, raw evidence, user identity, action parameters,
    # report notes or hypothesized causes. A recorded plan is not proof that
    # every action was performed or caused recovery.
    return {'plan_id':plan.pk,'prior_occurrence':past['occurrences'],
        'verified_at':event.created_at.isoformat(),
        'outcome':'historically_verified_recovery',
        'recorded_action_kinds':[a['kind'] for a in plan.action_snapshot]}


def retrieve(job, actor, now=None):
    from .workflow import enabled, incident_scope, proposer
    if (not settings.OPSHUB_RAG_INCIDENT_MEMORY_ENABLED or not enabled()
            or not settings.OPSHUB_RECOVERY_VERIFICATION_ENABLED
            or not proposer(actor) or actor.pk != job.owner_id or not job.incident_id):
        return None
    now = now or timezone.now()
    scope = incident_scope(job.incident)
    # Same incident only; never cross-resource or cross-owner search.
    events = PlanEvent.objects.filter(plan__owner_id=job.owner_id,
        plan__incident_id=job.incident_id, plan__schema_version=2,
        plan__state=S.PASSED, from_state=S.VERIFY, to_state=S.PASSED,
        digest=F('plan__digest'),created_at__range=(now-WINDOW,now)
        ).exclude(plan__job_id=job.pk).order_by('-created_at','-pk').select_related(
            'plan','plan__job','plan__recovery','plan__recovery__report')
    cases, seen = [], set()
    for event in events[:MAX_EVENTS]:
        if event.plan_id in seen:
            continue
        seen.add(event.plan_id)
        try:
            item = _case(event,job,scope,now)
        except (ValueError,TypeError,KeyError,AttributeError,RecursionError,OverflowError):
            continue
        if item is not None:
            cases.append(item)
            if len(cases)>=MAX_CASES:
                break
    return {'status':'matched' if cases else 'no_verified_history',
        'match':'same_incident_prior_occurrence','cases':cases,
        'note':'Historical recovery is not proof of root cause, action execution, current recovery or authorization.'}
