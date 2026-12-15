"""Deterministic advisory self-healing policy and optional restrictive dispatch gate.

No model calls, auto-approval, commands, network I/O or mutation of infrastructure.
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.collector.docker_recovery import lifetime
from apps.collector.models import DockerMetric, SourceHeartbeat
from apps.incidents.models import Incident
from apps.incidents.services import incident_fingerprint
from . import remediation_rehearsal as binding, remediation_stop, workflow_policy
from .live_recovery import KEYS
from .models import DiagnosticJob, HealingAssessment, RemediationDispatch
from .workflow import enabled, eligible, incident_scope, proposer, WorkflowConflict

FRESH = timedelta(seconds=90)
WINDOW = timedelta(hours=24)
MAX_TARGETS = 25
CONDITIONS = ('container_not_running', 'container_healthcheck')


def available():
    return enabled() and settings.OPSHUB_HEALING_POLICY_ENABLED


def rules():
    """Exact deployment-owned resource rules; invalid configuration denies all."""
    try:
        raw = settings.OPSHUB_HEALING_POLICY
        if not isinstance(raw, str) or len(raw.encode()) > 16384:
            return {}
        data = json.loads(raw, object_pairs_hook=binding._unique)
        if not isinstance(data, dict) or set(data) != {'docker'}:
            return {}
        entries = data['docker']
        if not isinstance(entries, dict) or not 1 <= len(entries) <= MAX_TARGETS:
            return {}
        for name, rule in entries.items():
            if (not isinstance(name, str) or not 1 <= len(name) <= 255 or name != name.strip()
                    or any(ord(c) < 32 or ord(c) == 127 for c in name)
                    or not isinstance(rule, dict)
                    or set(rule) != {'min_score', 'cooldown_minutes', 'daily_budget', 'failure_limit'}
                    or any(type(v) is not int for v in rule.values())
                    or not 90 <= rule['min_score'] <= 100
                    or not 5 <= rule['cooldown_minutes'] <= 1440
                    or not 1 <= rule['daily_budget'] <= 10
                    or not 1 <= rule['failure_limit'] <= 3):
                return {}
        return entries
    except (ValueError, TypeError, RecursionError):
        return {}


def _target(incident):
    scope = incident_scope(incident)
    rule = workflow_policy._rule(scope)
    env = rule.get('environment')
    if (env not in ('development', 'staging') or type(rule.get('blast_radius')) is not int
            or rule['blast_radius'] != 1
            or not all(isinstance(rule.get(key), list) and 'restart_container' in rule[key]
                       and all(isinstance(v, str) and v in workflow_policy.CHANGE_KINDS for v in rule[key])
                       for key in ('allow', 'rollback_verified'))):
        return None
    try:
        return binding._target(SimpleNamespace(scope=scope, policy_snapshot={'environment': env}))
    except WorkflowConflict:
        return None


def _observation(incident, target, now):
    """Check trusted collector projection and exact incident symptom, not AI text."""
    row = DockerMetric.objects.filter(container_name=incident.resource).order_by('-timestamp', '-pk').first()
    beat = SourceHeartbeat.objects.filter(source='docker').first()
    try:
        if row is None or beat is None or not isinstance(row.raw_stats, dict):
            return None
        obs = row.raw_stats.get('recovery_inspect')
        if (not isinstance(obs, dict) or set(obs) != KEYS or type(obs['version']) is not int
                or obs['version'] != 1 or obs['container_id'] != target['container_id']
                or obs['environment'] != target['environment']):
            return None
        stamp = datetime.fromisoformat(obs['inspected_at'])
        started = lifetime(obs['started_at'])
        count = obs['restart_count']
        if (stamp.tzinfo is None or row.timestamp is None
                or not now - FRESH <= row.timestamp <= stamp <= beat.last_success <= now
                or started > stamp
                or type(count) is not int or not 0 <= count < 2**31 or count != row.restart_count
                or type(obs['running']) is not bool
                or any(obs[k] is not False for k in ('paused', 'restarting', 'oom_killed'))
                or row.oom_killed or row.status != obs['status']
                or row.raw_stats.get('health_status') != (obs['health'] if obs['health'] is not None else 'unknown')):
            return None
        condition = ('container_not_running' if obs['status'] == 'exited' and not obs['running']
                     else 'container_healthcheck' if obs['status'] == 'running' and obs['running']
                     and obs['health'] == 'unhealthy' else None)
        if condition is None or incident.fingerprint != incident_fingerprint('docker', incident.resource, condition):
            return None
        if obs['health'] not in (None, 'starting', 'healthy', 'unhealthy'):
            return None
        return {k: obs[k] for k in ('status', 'running', 'health', 'restart_count', 'started_at')}
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None


def _diagnostic(incident, now, job=None):
    if job is None:
        job = DiagnosticJob.objects.filter(incident=incident, status=DiagnosticJob.Status.COMPLETE).order_by('-finished_at', '-pk').first()
    if job is None or job.incident_id != incident.pk:
        return False
    job.incident = incident
    owner = binding._fresh_user(job.owner_id)
    return bool(owner and proposer(owner) and eligible(job, now))


def evaluate(incident, now=None, *, job=None, preflight=None):
    """Pure decision except bounded DB reads; no authorization is ever issued."""
    now = now or timezone.now()
    result = {'version': 1, 'scope': incident_scope(incident), 'decision': 'blocked',
              'reason': 'policy_disabled', 'score': 0, 'policy_revision': '',
              'risk': 'unknown', 'approval_required': True, 'execution_authorized': False}
    def deny(reason):
        result['reason'] = reason
        return result
    if not available():
        return result
    rule = rules().get(incident.resource) if incident.source == 'docker' else None
    if rule is None:
        return deny('not_allowlisted')
    target = _target(incident)
    if target is None:
        return deny('unsafe_target_policy')
    result.update(risk='high', policy_revision=binding._hash({'rule': rule, 'target': target,
                  'workflow': workflow_policy._rule(incident_scope(incident)), 'version': 1}))
    if (incident.status == Incident.Status.RESOLVED or not isinstance(incident.metadata, dict)
            or incident.metadata.get('ml_advisory') is True or incident.ml_signals.exists()
            or not now - FRESH <= incident.last_seen <= now):
        return deny('inactive_or_stale_incident')
    if remediation_stop.active_epoch() is None:
        return deny('emergency_stop')
    claims = RemediationDispatch.objects.filter(claimed_at__isnull=False)
    recent = claims.filter(claimed_at__gte=now-WINDOW)
    # Permanent fences are not relaxed by budget expiry or recovery.
    related = claims.filter(Q(resource=target['resource']) | Q(container_id=target['container_id']))
    # Any unknown or interrupted claim anywhere in the secure executor opens the breaker.
    if claims.filter(status__in=('unknown', 'claimed')).exists():
        return deny('circuit_open_unresolved_claim')
    if recent.filter(Q(plan__state__in=('verification_failed', 'cancelled'))
            | Q(escalation__isnull=False)).count() >= rule['failure_limit']:
        return deny('circuit_open_failures')
    if recent.count() >= rule['daily_budget']:
        return deny('action_budget_exhausted')
    if related.filter(claimed_at__gte=now-timedelta(minutes=rule['cooldown_minutes'])).exists():
        return deny('target_cooldown')
    if related.exists():
        return deny('permanent_target_fence')
    obs = _observation(incident, target, now)
    if obs is None:
        return deny('no_fresh_matching_telemetry')
    result['score'] = 75
    if preflight is not None and any(obs[key] != preflight.get(key) for key in obs):
        return deny('preflight_telemetry_disagree')
    if not _diagnostic(incident, now, job):
        return deny('no_current_diagnostic')
    result['score'] += 15
    if incident.occurrence_count >= 2:
        result['score'] += 10
    if result['score'] < rule['min_score']:
        return deny('insufficient_evidence_score')
    result.update(decision='review_required', reason='eligible_for_human_review')
    return result


def require(plan, observation, now):
    """Additional deny-only check inside existing grant/claim locking protocol."""
    result = evaluate(plan.incident, now, job=plan.job, preflight=observation)
    if result['decision'] != 'review_required':
        raise WorkflowConflict('Self-healing policy blocked secure dispatch: ' + result['reason'])
    return result['policy_revision']


@transaction.atomic
def _record(incident_id):
    incident = Incident.objects.select_for_update().get(pk=incident_id)
    now = timezone.now()
    result = evaluate(incident, now)
    digest = binding._hash(result)
    row = HealingAssessment.objects.filter(incident=incident).first()
    changed = row is None or row.digest != digest
    HealingAssessment.objects.update_or_create(incident=incident, defaults={
        'snapshot': result, 'decision': result['decision'], 'digest': digest, 'evaluated_at': now})
    if changed:
        AuditEvent.objects.create(actor='system', action='self_healing_assessment',
            resource_type='healing_assessment', resource_id=str(incident.pk),
            payload={'digest': digest, 'decision': result['decision'], 'reason': result['reason'],
                     'score': result['score'], 'execution_authorized': False})
    return changed


def sweep():
    if not available():
        return 0
    # At most two supported fingerprints per configured resource. No arbitrary scanning.
    names = rules()
    if not names:
        return 0
    fingerprints = [incident_fingerprint('docker', name, condition) for name in names for condition in CONDITIONS]
    ids = list(Incident.objects.filter(source='docker', fingerprint__in=fingerprints)
               .order_by('pk').values_list('pk', flat=True)[:MAX_TARGETS * len(CONDITIONS)])
    return sum(int(_record(pk)) for pk in ids)


def panel(plan):
    if not available():
        return None
    return evaluate(plan.incident, job=plan.job)
