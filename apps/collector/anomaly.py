"""Bounded, sample-based Docker statistics. No remediation or alert side effects."""
from math import isfinite, sqrt
from statistics import fmean, stdev

REFERENCE = 20
RECENT = 5
WINDOW = REFERENCE + RECENT
ALPHA = 0.3
LIMIT = 3.0
# Minimum scale in CPU percentage points and MiB for nearly flat series.
FLOORS = {'cpu_percent': 1.0, 'mem_usage_mb': 1.0}


def valid(value):
    return type(value) in (int, float) and 0 <= value <= 1e15 and isfinite(value)


def usable_stats(stats):
    """Do not learn from missing counters or Docker's reset/first-read zeros."""
    try:
        old, new = stats['precpu_stats'], stats['cpu_stats']
        before, after = (s['cpu_usage']['total_usage'] for s in (old, new))
        start, end = old['system_cpu_usage'], new['system_cpu_usage']
        counters = (before, after, start, end, stats['memory_stats']['usage'])
        return (all(type(x) is int and x >= 0 for x in counters)
                and end > start > 0 and after >= before
                and valid(new.get('online_cpus', 1)) and new.get('online_cpus', 1) > 0)
    except (KeyError, TypeError, AttributeError):
        return False


def score(values, floor):
    baseline = values[:REFERENCE]
    mean = fmean(baseline)
    scale = max(stdev(baseline), floor)
    z = (values[-1] - mean) / scale
    ewma = mean
    for x in values[REFERENCE:]:
        ewma += ALPHA * (x - ewma)
    variance_factor = ALPHA / (2 - ALPHA) * (1 - (1 - ALPHA) ** (2 * RECENT))
    shift = (ewma - mean) / (scale * sqrt(variance_factor))
    return dict(value=values[-1], mean=mean, scale=scale, z_score=z,
                ewma=ewma, ewma_score=shift, spike=abs(z) >= LIMIT,
                shift=abs(shift) >= LIMIT)


def advance(history, sample):
    window = history[-(WINDOW - 1):] + [sample]
    if any(not isinstance(row, dict) or not all(valid(row.get(k)) for k in FLOORS)
           for row in window):
        raise ValueError('Invalid Docker observation')
    if len(window) < WINDOW:
        return window, {'status': 'warming', 'count': len(window)}
    metrics = {k: score([row[k] for row in window], floor) for k, floor in FLOORS.items()}
    flagged = any(m['spike'] or m['shift'] for m in metrics.values())
    return window, {'status': 'anomaly' if flagged else 'normal', 'metrics': metrics}


def record(name, identity, payload):
    from django.conf import settings
    from django.db import transaction
    from .models import DockerBaseline

    at = payload['timestamp']
    with transaction.atomic():
        row, created = DockerBaseline.objects.select_for_update().get_or_create(
            container_name=name, defaults={'observed_at': at, 'identity': identity})
        if not created and at <= row.observed_at:
            return
        if row.identity != identity or (at - row.observed_at).total_seconds() > 7200:
            row.history = []
        previous = row.result.get('predictive_alerts', {}) if row.history else {}
        sample = {key: payload[key] for key in FLOORS}
        if getattr(settings, 'OPSHUB_FORECAST_ENABLED', False):
            sample['observed_epoch'] = at.timestamp()
        row.history, row.result = advance(row.history, sample)
        if getattr(settings, 'OPSHUB_ISOLATION_FOREST_ENABLED', False) and len(row.history) == WINDOW:
            from .isolation import evaluate
            row.result['isolation_forest'] = evaluate(row.history[:REFERENCE], row.history[-1])
        if getattr(settings, 'OPSHUB_PREDICTIVE_ALERTS_ENABLED', False):
            from functools import partial
            from django.utils import timezone
            from .predictive_alerts import evaluate as evaluate_alerts, notify

            limits = settings.OPSHUB_PREDICTIVE_LIMITS.get(name)
            if limits:
                alerts = evaluate_alerts(row.history, at.timestamp(), timezone.now().timestamp(),
                                         settings.OPSHUB_PREDICTIVE_SECONDS, limits, previous)
                row.result['predictive_alerts'] = alerts
                for key, alert in alerts.items():
                    prior = previous.get(key, {})
                    if alert['status'] == 'active' and prior.get('status') != 'active':
                        transaction.on_commit(partial(notify, name, key, alert), robust=True)
        if getattr(settings, 'OPSHUB_DRIFT_ENABLED', False):
            from .ml_evaluation import drift
            row.result['drift'] = drift(row.history)
        row.identity, row.observed_at = identity, at
        row.save()
