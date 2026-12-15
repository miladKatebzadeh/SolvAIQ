"""Local advance warnings, isolated from incident and remediation inputs."""
import json
import logging
from statistics import median

from .anomaly import FLOORS, valid
from .forecast import forecast

logger = logging.getLogger(__name__)


def parse_limits(raw):
    limits = json.loads(raw)
    if not isinstance(limits, dict) or not limits:
        raise ValueError('Provide per-container limits')
    for name, metrics in limits.items():
        if (not name.strip() or len(name) > 255 or not isinstance(metrics, dict)
                or not metrics or set(metrics) - FLOORS.keys()
                or any(not valid(x) or x == 0 for x in metrics.values())):
            raise ValueError('Invalid container or metric limit')
    return limits


def evaluate(history, observed, now, horizon, limits, previous):
    report = forecast(history, observed, now, horizon, limits)
    if report['status'] != 'ready':
        return {}
    samples = history[-report['samples']:]
    times = [sample['observed_epoch'] for sample in samples]
    freshness = 3 * median(b - a for a, b in zip(times, times[1:]))
    warnings = {}
    for key, limit in limits.items():
        metric = report['metrics'][key]
        if metric['limit_status'] != 'projected_at_or_above':
            continue
        crossing = observed + metric['crossing_seconds']
        expires = min(crossing, observed + freshness)
        if expires <= now:
            continue
        prior = previous.get(key, {})
        confirmed = (prior.get('limit') == limit and prior.get('horizon_seconds') == horizon
                     and prior.get('expires_at', 0) > now)
        warnings[key] = dict(
            status='active' if confirmed else 'pending',
            since=prior['since'] if confirmed else observed,
            horizon_seconds=horizon, limit=limit, latest=metric['latest'],
            predicted=metric['predicted'], crossing_at=crossing, expires_at=expires)
    return warnings


def notify(name, key, warning):
    from django.utils import timezone
    if warning['expires_at'] <= timezone.now().timestamp():
        return
    logger.warning('Docker predictive alert %s', json.dumps(
        dict(container=name, metric=key, **warning), allow_nan=False))
