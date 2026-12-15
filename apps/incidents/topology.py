"""Read-only, event-anchored correlation over declared upstream paths."""
import os
from datetime import timedelta

from django.conf import settings

from apps.knowledge.graph_retrieval import MAX_HOPS, parse_graph, traverse
from .models import IncidentEvent

MAX_PER_NODE = 20
SIGNALS = (IncidentEvent.EventType.CREATED, IncidentEvent.EventType.OCCURRENCE,
           IncidentEvent.EventType.REOPENED)


def correlate(event_id, seconds=300):
    if (not settings.OPSHUB_RAG_GRAPH_ENABLED or not settings.OPSHUB_CONTROLLED_WORKFLOW_ENABLED
            or not settings.OPSHUB_DJANGO_UI_ENABLED or os.getenv('OPSHUB_WORKSPACE_ID')):
        raise ValueError('Correlation requires the local controlled dependency graph')
    if not 1 <= event_id < 2**63 or not 1 <= seconds <= 3600:
        raise ValueError('Use a positive event ID and a window of 1..3600 seconds')
    graph = parse_graph(settings.OPSHUB_RAG_GRAPH_JSON)
    signals = IncidentEvent.objects.filter(event_type__in=SIGNALS)
    anchor = signals.filter(pk=event_id).values(
        'incident_id', 'incident__source', 'incident__resource', 'created_at').first()
    if not anchor:
        raise ValueError('Expected a created, occurrence or reopened event')
    end = anchor['created_at']
    root = graph.targets.get((anchor['incident__source'], anchor['incident__resource']))
    report = dict(event_id=event_id, incident_id=anchor['incident_id'], root=root,
                  observed_at=end.isoformat(), window_seconds=seconds, status='unmapped',
                  checked_nodes=[], correlations=[], truncated_nodes=[], traversal_truncated=False,
                  note='Temporal association only. No causal inference or action authorization.')
    if root is None:
        return report

    paths, _ = traverse(graph, root)
    report['traversal_truncated'] = any(
        left in paths and len(paths[left]) <= MAX_HOPS and right not in paths
        for left, right in graph.edges)
    targets = {node: identity for identity, node in graph.targets.items()}
    recent = signals.filter(created_at__range=(end - timedelta(seconds=seconds), end))
    for node, path in paths.items():
        if node == root:
            continue
        report['checked_nodes'].append(node)
        source, resource = targets[node]
        # Independent caps keep one noisy dependency from hiding the others.
        events = list(recent.filter(incident__source=source, incident__resource=resource)
                      .order_by('-created_at', '-id')
                      .values('id', 'incident_id', 'event_type', 'created_at')[:MAX_PER_NODE + 1])
        if len(events) > MAX_PER_NODE:
            report['truncated_nodes'].append(node)
        if events:
            evidence = [dict(event_id=e['id'], incident_id=e['incident_id'], type=e['event_type'],
                             lag_seconds=(end - e['created_at']).total_seconds())
                        for e in events[:MAX_PER_NODE]]
            report['correlations'].append(dict(node=node, path=list(path), hops=len(path) - 1,
                                               events=evidence))
    report['status'] = 'matched' if report['correlations'] else 'no_match'
    return report
