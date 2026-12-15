"""Single-query Isolation Forest for bounded Docker reference windows."""
from math import ceil, log2
from random import Random

TREES = 64
THRESHOLD = 0.60
SEED = 9012


def _correction(n):
    # Expected additional search length in a leaf with n observations.
    return 2 * sum(1 / i for i in range(2, n + 1))


def _path(points, query, depth_limit, rng):
    # Generate only the branch visited by the held-out observation.
    depth = 0
    while len(points) > 1 and depth < depth_limit:
        splits = []
        for axis, column in enumerate(zip(*points)):
            low, high = min(column), max(column)
            if low < high:
                splits.append((axis, low, high))
        if not splits:
            break
        axis, low, high = rng.choice(splits)
        cut = low + rng.random() * (high - low)
        if cut >= high:  # Rounding at adjacent floating-point values.
            cut = low
        left = query[axis] <= cut
        points = [p for p in points if (p[axis] <= cut) == left]
        depth += 1
    return depth + _correction(len(points))


def evaluate(reference, sample):
    """Use prevalidated CPU and memory pairs from the collector."""
    def pair(row):
        return row['cpu_percent'], row['mem_usage_mb']

    points = [pair(row) for row in reference]
    if len(set(points)) < 2:
        return {'status': 'insufficient_variation'}
    query = pair(sample)
    limit = ceil(log2(len(points)))
    rng = Random(SEED)
    mean_path = sum(_path(points, query, limit, rng) for _ in range(TREES)) / TREES
    score = 2 ** (-mean_path / _correction(len(points)))
    return {'status': 'anomaly' if score >= THRESHOLD else 'normal',
            'score': score, 'threshold': THRESHOLD, 'trees': TREES,
            'reference_count': len(points)}
