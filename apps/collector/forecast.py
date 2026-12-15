"""Short-horizon Theil-Sen extrapolation on paired Docker observations."""
from statistics import median

from .anomaly import FLOORS, WINDOW, valid

MIN_SAMPLES = 8


def _estimate(times, values, horizon, limit):
    # Time is relative to the final observation, so the intercept is the fitted
    # level at that instant. Median slopes reduce sensitivity to isolated spikes.
    slope = median((values[j] - values[i]) / (times[j] - times[i])
                   for j in range(len(times)) for i in range(j))
    level = median(v - slope * t for t, v in zip(times, values))
    predicted = max(0.0, level + slope * horizon)
    result = dict(latest=values[-1], slope_per_minute=slope * 60, predicted=predicted)
    if limit is not None:
        result['limit'] = limit
        if values[-1] >= limit:
            result['limit_status'] = 'already_at_or_above'
        elif predicted >= limit:
            result['limit_status'] = 'projected_at_or_above'
            result['crossing_seconds'] = (limit - level) / slope if level < limit else 0.0
        else:
            result['limit_status'] = 'below_at_horizon'
    return result


def forecast(history, observed, now, horizon, limits):
    if not 1 <= horizon <= 3600 or any(
            x is not None and (not valid(x) or x == 0) for x in limits.values()):
        raise ValueError('Use a horizon of 1..3600 seconds and positive finite limits')
    if not isinstance(history, list) or not valid(observed) or not valid(now):
        return {'status': 'invalid'}
    recent = []
    for row in reversed(history[-WINDOW:]):
        if not isinstance(row, dict):
            return {'status': 'invalid'}
        if 'observed_epoch' not in row:
            break  # Older or disabled collectors provide no per-sample timestamps.
        if not all(valid(row.get(k)) for k in (*FLOORS, 'observed_epoch')):
            return {'status': 'invalid'}
        recent.append(row)
    recent.reverse()
    times = [r['observed_epoch'] - observed for r in recent]
    gaps = [b - a for a, b in zip(times, times[1:])]
    if now < observed or (times and times[-1] != 0) or any(g <= 0 or g > 7200 for g in gaps):
        return {'status': 'invalid'}
    result = dict(samples=len(times), horizon_seconds=horizon)
    if len(times) < MIN_SAMPLES:
        return dict(result, status='warming')
    result['span_seconds'] = -times[0]
    if now - observed >= horizon or now - observed > 3 * median(gaps):
        return dict(result, status='stale')
    if horizon > result['span_seconds']:
        return dict(result, status='insufficient_span')
    metrics = {k: _estimate(times, [r[k] for r in recent], horizon, limits.get(k))
               for k in FLOORS}
    return dict(result, status='ready', metrics=metrics)
