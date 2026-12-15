"""Independent, read-only recovery evidence. Only the workflow can close a plan."""
from datetime import datetime, timedelta

from apps.collector.models import DockerMetric, JenkinsBuild, PrometheusAlert, SourceHeartbeat
from apps.incidents.models import Incident
from apps.incidents.services import alert_label_key, incident_fingerprint
from .models import RecoveryCheck
from . import live_recovery

WINDOW = timedelta(minutes=30)
FRESH = timedelta(seconds=90)
STABILITY = timedelta(minutes=2)
TERMINAL = ('expired', 'recurred', 'invalid')


def enroll(plan, report):
    RecoveryCheck.objects.create(plan=plan, report=report, checked_at=report.created_at,
        deadline=report.created_at + WINDOW)


def _matches(incident, condition):
    return incident.fingerprint == incident_fingerprint(incident.source, incident.resource, condition)


def _docker(incident):
    health_check = _matches(incident, 'container_healthcheck')
    if not health_check and not _matches(incident, 'container_not_running'):
        return None
    row = DockerMetric.objects.filter(container_name=incident.resource).exclude(timestamp=None).order_by(
        '-timestamp', '-pk').only('timestamp', 'status', 'oom_killed', 'restart_count', 'raw_stats').first()
    if not row or not isinstance(row.raw_stats, dict):
        return None
    health = row.raw_stats.get('health_status')
    healthy = (row.status.strip().lower() == 'running' and not row.oom_killed
        and row.restart_count >= 0 and (health == 'healthy' or
            (not health_check and health in (None, 'unknown', 'none'))))
    return row.timestamp, healthy, str(row.restart_count)


def _jenkins(incident, start, now):
    if not _matches(incident, 'job_failure') or not incident.last_occurrence_key.isdecimal():
        return None
    row = JenkinsBuild.objects.filter(job_name=incident.resource).order_by(
        '-build_number', '-updated_at', '-pk').only('build_number', 'updated_at', 'result').first()
    heartbeat = SourceHeartbeat.objects.filter(source='jenkins').first()
    if (not row or not heartbeat or heartbeat.last_success > now or not row.updated_at or not start < row.updated_at <= heartbeat.last_success
            or row.build_number <= int(incident.last_occurrence_key)):
        return None
    return row.updated_at, row.result.strip().upper() == 'SUCCESS', str(row.build_number)


def _alert(incident):
    rows = PrometheusAlert.objects.filter(metric_name=incident.resource)
    if incident.source == 'alertmanager':
        rows = rows.filter(metric_type='alertmanager')
    else:
        rows = rows.exclude(metric_type='alertmanager')
    # Bound work even for many label sets. Never infer clearance from absence.
    for row in rows.exclude(updated_at=None).order_by('-updated_at', '-pk')[:200]:
        condition = f'{row.metric_type}:{row.metric_name}'
        key = alert_label_key(row)
        if key:
            condition += ':' + key
        if _matches(incident, condition):
            return row.updated_at, row.alert_status.strip().upper() == 'NORMAL', key
    return None


def _observation(incident, start, now):
    if incident.source == 'docker':
        return _docker(incident)
    if incident.source == 'jenkins':
        return _jenkins(incident, start, now)
    if incident.source in ('prometheus', 'alertmanager'):
        return _alert(incident)
    return None


def _reset(check, status, reason):
    check.samples, check.baseline = [], ''
    return status, reason


def _assess(check, plan, now, scope, digest):
    report = check.report
    if (report.plan_id != plan.pk or report.from_state != 'manual' or report.to_state != 'verify'
            or report.digest != plan.digest or digest != plan.digest):
        return _reset(check, 'invalid', 'Outcome report or plan integrity changed.')
    if scope != plan.scope:
        return _reset(check, 'recurred', 'Incident occurrence or scope changed. Reassess the incident.')
    if now >= check.deadline:
        return _reset(check, 'expired', 'Observation window expired. A new plan is required.')
    dispatch = live_recovery.claimed(plan)
    if dispatch:
        observed = live_recovery.observation(plan, dispatch, report, now)
    else:
        observed = _observation(plan.incident, report.created_at, now)
    if not observed:
        return _reset(check, 'unknown', 'No matching post-report identity-bound observation available.' if dispatch
            else 'No matching post-report observation available.')
    stamp, healthy, baseline = observed
    if not report.created_at < stamp <= now or now - stamp > FRESH:
        return _reset(check, 'unknown', 'Observation is stale, pre-report or future-dated.')
    if not healthy:
        return _reset(check, 'unhealthy', 'The latest source observation does not confirm recovery.')
    if plan.incident.status != Incident.Status.RESOLVED:
        return _reset(check, 'pending', 'Waiting for the incident ledger to record resolution.')
    if check.samples:
        previous = datetime.fromisoformat(check.samples[-1])
        if stamp < previous or stamp - previous > FRESH or baseline != check.baseline:
            check.samples = []
        elif stamp == previous:
            return check.status, check.reason
    check.baseline = baseline
    check.samples.append(stamp.isoformat())
    # Preserve the beginning of the uninterrupted streak and the latest observations.
    check.samples = check.samples[:1] + check.samples[1:][-2:]
    if len(check.samples) >= 3 and stamp - datetime.fromisoformat(check.samples[0]) >= STABILITY:
        return 'recovered', 'Stable source evidence and resolved incident. Independent review required.'
    return 'observing', 'Waiting for three distinct observations spanning at least two minutes.'


def refresh(check, plan, now, scope, digest):
    if check.status in TERMINAL:
        return False
    previous = check.status
    check.status, check.reason = _assess(check, plan, now, scope, digest)
    check.checked_at = now
    check.save()
    return previous != check.status
