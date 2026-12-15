"""Temporal DBSCAN within exact source/resource partitions."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import timedelta

MAX_EVENTS = 500


def _groups(rows, radius, minimum):
    # Rows are sorted by time then ID. Intervals include the point itself.
    times = [row['created_at'] for row in rows]
    intervals = [(bisect_left(times, t - radius), bisect_right(times, t + radius))
                 for t in times]
    labels = [None] * len(rows)
    groups = []
    for i, (start, stop) in enumerate(intervals):
        if labels[i] is not None or stop - start < minimum:
            continue
        label = len(groups)
        groups.append([])
        labels[i] = label
        queue = [i]
        for point in queue:
            first, last = intervals[point]
            if last - first < minimum:
                continue
            for j in range(first, last):
                if labels[j] is None:
                    labels[j] = label
                    queue.append(j)
    noise = []
    for row, label in zip(rows, labels):
        if label is None:
            noise.append(row['id'])
        else:
            groups[label].append(row)
    return groups, noise


def cluster_events(events, epsilon_seconds=300, min_samples=3):
    if not 1 <= epsilon_seconds <= 3600 or not 2 <= min_samples <= MAX_EVENTS:
        raise ValueError('Invalid DBSCAN parameters')
    if len(events) > MAX_EVENTS:
        raise ValueError('Too many events')
    partitions = defaultdict(list)
    for row in sorted(events, key=lambda e: (e['created_at'], e['id'])):
        partitions[row['incident__source'], row['incident__resource']].append(row)
    clusters, noise = [], []
    for (source, resource), rows in partitions.items():
        if not resource.strip() or not source.strip():
            noise.extend(row['id'] for row in rows)
            continue
        groups, isolated = _groups(rows, timedelta(seconds=epsilon_seconds), min_samples)
        noise.extend(isolated)
        for group in groups:
            clusters.append(dict(source=source, resource=resource,
                                 start=group[0]['created_at'].isoformat(),
                                 end=group[-1]['created_at'].isoformat(),
                                 event_ids=[row['id'] for row in group],
                                 incident_ids=sorted({row['incident_id'] for row in group}),
                                 count=len(group)))
    return dict(epsilon_seconds=epsilon_seconds, min_samples=min_samples,
                events_examined=len(events), clusters=clusters, noise_event_ids=noise)
