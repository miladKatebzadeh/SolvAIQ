"""Bounded replay of one continuous Docker series, in observation order."""
from bisect import bisect_right
from math import sqrt
from statistics import fmean

from .anomaly import FLOORS, REFERENCE, WINDOW, advance, valid
from .forecast import MIN_SAMPLES, forecast
from .isolation import evaluate as isolate

MAX_ROWS = 500
DRIFT_THRESHOLD = 0.60


def drift(rows):
    """Two-sample empirical KS distance, using non-overlapping adjacent windows."""
    size = min(len(rows) // 2, 100)
    if size < 10:
        return {'status': 'warming', 'samples': len(rows)}
    metrics = {}
    for key in FLOORS:
        old = sorted(row[key] for row in rows[-2 * size:-size])
        new = sorted(row[key] for row in rows[-size:])
        distance = max(abs(bisect_right(old, x) - bisect_right(new, x))
                       for x in old + new) / size
        metrics[key] = dict(ks=distance, mean_change=fmean(new) - fmean(old),
                            flagged=distance >= DRIFT_THRESHOLD)
    return dict(status='ready', window_size=size, threshold=DRIFT_THRESHOLD, metrics=metrics)


def _classification(pairs):
    tp = sum(actual and predicted for actual, predicted in pairs)
    fp = sum(not actual and predicted for actual, predicted in pairs)
    fn = sum(actual and not predicted for actual, predicted in pairs)
    tn = len(pairs) - tp - fp - fn
    return dict(scored=len(pairs), tp=tp, fp=fp, fn=fn, tn=tn,
                precision=tp / (tp + fp) if tp + fp else None,
                recall=tp / (tp + fn) if tp + fn else None,
                f1=2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else None)


def _errors(values):
    if not values:
        return None
    return dict(mae=fmean(abs(x) for x in values), rmse=sqrt(fmean(x*x for x in values)))


def evaluate(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ROWS:
        raise ValueError('Expected 1..500 observations')
    labels = {'statistical': [], 'isolation_forest': []}
    errors = {k: [] for k in FLOORS}
    naive = {k: [] for k in FLOORS}
    history = []
    previous = None
    for row in rows:
        if (not isinstance(row, dict) or not all(valid(row.get(k)) for k in FLOORS)
                or ('anomaly' in row and type(row['anomaly']) is not bool)):
            raise ValueError('Invalid metric or anomaly label')
        at = row.get('observed_epoch')
        if 'observed_epoch' in row and (not valid(at) or (
                previous is not None and not 0 < at - previous <= 7200)):
            raise ValueError('Invalid timestamp, ordering or gap')
        # Only the target time is known here. Hold out both target metrics.
        if previous is not None and at is not None and len(history) >= MIN_SAMPLES:
            gap = at - previous
            if 1 <= gap <= 3600:
                result = forecast(history, previous, previous, gap, {})
                if result['status'] == 'ready':
                    for key in FLOORS:
                        errors[key].append(result['metrics'][key]['predicted'] - row[key])
                        naive[key].append(history[-1][key] - row[key])
        sample = {k: v for k, v in row.items() if k in FLOORS or k == "observed_epoch"}
        history, result = advance(history, sample)
        previous = at
        if len(history) == WINDOW and 'anomaly' in row:
            labels['statistical'].append((row['anomaly'], result['status'] == 'anomaly'))
            forest = isolate(history[:REFERENCE], sample)
            if forest['status'] != 'insufficient_variation':
                labels['isolation_forest'].append((row['anomaly'], forest['status'] == 'anomaly'))
    return dict(samples=len(rows), labeled=sum('anomaly' in row for row in rows),
                classification={k: _classification(v) for k, v in labels.items()},
                forecast=dict(scored=len(errors['cpu_percent']),
                              metrics={k: dict(theil_sen=_errors(errors[k]),
                                               persistence=_errors(naive[k])) for k in FLOORS}),
                drift=drift(rows))
