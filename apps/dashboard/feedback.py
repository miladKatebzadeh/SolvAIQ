"""Owner-scoped advisory ranking. No model calls, policy changes or execution."""
import json
from datetime import timedelta

from django.conf import settings
from django.db.models import F
from django.utils import timezone

from apps.mcp.action_schema import model_candidates
from .models import PlanEvent, RemediationPlan
from .workflow_policy import assess

S = RemediationPlan.State


def candidates(report, source):
    """Validate persisted suggestions before using them as a comparison baseline."""
    try:
        reply = json.dumps({'incident_detected': True,
            'action_candidates': report.get('action_candidates', [])}, ensure_ascii=False)
    except (ValueError, TypeError, RecursionError):
        return []
    return model_candidates(reply, source)


def _key(item):
    return item['kind'], item['parameters'].get('window_minutes')


def _summary(actions):
    return ' → '.join(kind if minutes is None else f'{kind} ({minutes} min)'
        for kind, minutes in map(_key, actions))


def _history(job, now):
    from .workflow import _digest
    events = PlanEvent.objects.filter(plan__owner_id=job.owner_id, plan__incident_id=job.incident_id,
        plan__schema_version=2, plan__state__in=[S.PASSED, S.FAILED], from_state=S.VERIFY,
        to_state=F('plan__state'), digest=F('plan__digest'), created_at__range=(now-timedelta(days=90), now)
        ).exclude(plan__job_id=job.pk).order_by('-created_at', '-pk').select_related('plan', 'plan__recovery')
    seen = set()
    for event in events[:50]:
        plan = event.plan
        if (plan.pk in seen or not event.actor_id_snapshot or event.actor_id_snapshot == str(job.owner_id)
                or not isinstance(plan.scope, dict) or not isinstance(plan.report_snapshot, dict)
                or 'action_candidates' not in plan.report_snapshot or _digest(plan) != event.digest):
            continue
        if any(plan.scope.get(k) != getattr(job.incident, k) for k in ('source', 'resource', 'fingerprint')):
            continue
        facts = assess(plan)
        if facts['reasons'] or facts != plan.policy_snapshot:
            continue
        seen.add(plan.pk)
        yield event


def guidance(job, actor):
    """Return only current suggestions, catalog labels, counts and visible plan IDs."""
    from .workflow import enabled, incident_scope, proposer
    if (not settings.OPSHUB_AGENTIC_FEEDBACK_ENABLED or not enabled() or not proposer(actor)
            or job.owner_id != actor.pk or not job.incident_id or job.status != 'complete'
            or not isinstance(job.result, dict) or job.result.get('engine_status') != 'ok'
            or job.result.get('review_scope') != incident_scope(job.incident)):
        return None
    items = candidates(job.result, job.incident.source)
    ranked = {_key(item): {**item, 'passed': 0, 'failed': 0, 'confirmed': 0} for item in items}
    recent = []
    totals = dict(plans=0, suggested=0, selected=0, helpful=0, unhelpful=0)
    for event in _history(job, timezone.now()):
        plan = event.plan
        actions = plan.action_snapshot
        passed = event.to_state == S.PASSED
        confirmed = passed and getattr(getattr(plan, 'recovery', None), 'status', None) == 'recovered'
        totals['plans'] += 1
        proposed = {_key(row) for row in candidates(plan.report_snapshot, plan.scope['source'])}
        totals['suggested'] += len(proposed)
        totals['selected'] += len(proposed.intersection(map(_key, actions)))
        if proposed and event.ai_rating in ('helpful', 'unhelpful'):
            totals[event.ai_rating] += 1
        if len(recent) < 5:
            recent.append(dict(pk=plan.pk, actions=_summary(actions), passed=passed, confirmed=confirmed))
        if len(actions) == 1:
            row = ranked.get(_key(actions[0]))
            if row:
                row['passed' if passed else 'failed'] += 1
                row['confirmed'] += int(confirmed)
    for row in ranked.values():
        # Add one prior pass and failure so untried candidates start neutral.
        row['score'] = (row['passed'] + 1) / (row['passed'] + row['failed'] + 2)
        row['repeat_failure'] = row['failed'] >= 2 and not row['passed']
    ordered = sorted(ranked.values(), key=lambda row: -row['score'])
    return dict(candidates=[row for row in ordered if not row['repeat_failure']],
        cautions=[row for row in ordered if row['repeat_failure']], recent=recent, totals=totals)
