"""Read-only verification for acknowledged live dispatch, never evidence of causation."""
import hashlib
from datetime import datetime

from apps.collector.docker_recovery import lifetime
from apps.collector.models import DockerMetric
from .models import RemediationDispatch

KEYS = {'version', 'container_id', 'environment', 'started_at', 'inspected_at',
        'restart_count', 'status', 'health', 'running', 'paused', 'restarting', 'oom_killed'}


def claimed(plan):
    return RemediationDispatch.objects.filter(plan=plan, claimed_at__isnull=False).first()


def observation(plan, dispatch, report, now):
    """Return (timestamp, healthy, stable lifetime key), or None for missing proof."""
    try:
        if (dispatch.status != 'acknowledged' or dispatch.finished_at is None
                or not dispatch.claimed_at <= dispatch.finished_at <= report.created_at <= now
                or plan.scope['source'] != 'docker' or plan.scope['resource'] != dispatch.resource):
            return None
        preflight = dispatch.preflight
        rehearsal = preflight.rehearsal
        target = rehearsal.target
        if (preflight.status != 'matched' or rehearsal.plan_id != plan.pk
                or rehearsal.plan_digest != plan.digest
                or target != {'source': 'docker', 'kind': 'restart_container',
                    'resource': dispatch.resource, 'container_id': dispatch.container_id,
                    'environment': plan.policy_snapshot['environment']}
                or target['environment'] not in ('development', 'staging')):
            return None
        row = DockerMetric.objects.filter(container_name=dispatch.resource).exclude(
            timestamp=None).order_by('-timestamp', '-pk').first()
        if row is None or not isinstance(row.raw_stats, dict):
            return None
        obs = row.raw_stats.get('recovery_inspect')
        if (not isinstance(obs, dict) or set(obs) != KEYS or type(obs['version']) is not int
                or obs['version'] != 1 or obs['container_id'] != dispatch.container_id
                or obs['environment'] != target['environment']):
            return None
        stamp = datetime.fromisoformat(obs['inspected_at'])
        started = lifetime(obs['started_at'])
        old = lifetime(preflight.observation['started_at'])
        count = obs['restart_count']
        old_count = preflight.observation['restart_count']
        if (stamp.tzinfo is None or not report.created_at < row.timestamp <= stamp <= now
                or not max(old, dispatch.claimed_at) < started <= stamp
                or type(count) is not int or type(old_count) is not int
                or not 0 <= old_count <= count < 2**31
                or count != row.restart_count
                or any(type(obs[k]) is not bool for k in ('running', 'paused', 'restarting', 'oom_killed'))):
            return None
        # Docker manual restart need not increment RestartCount. Require a new
        # StartedAt instead, and restart count must not go backwards.
        healthy = (obs['status'] == row.status == 'running' and obs['running']
                   and not obs['paused'] and not obs['restarting'] and not obs['oom_killed']
                   and not row.oom_killed and obs['health'] == 'healthy'
                   and row.raw_stats.get('health_status') == 'healthy')
        baseline = hashlib.sha256(
            f"{dispatch.container_id}:{obs['started_at']}:{count}".encode()).hexdigest()
        return stamp, healthy, baseline
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None
