"""Declared downstream exposure, not observed failure propagation or a safety proof."""
from collections import deque
from datetime import timedelta
import hashlib
import json
import os

from django.conf import settings
from django.db.models import F
from django.utils import timezone

from apps.knowledge.graph_retrieval import parse_graph
from .models import Incident
from .prioritization import _rows
from .signals import stamp, valid_resource

MAX_RETURNED = 12
MAX_HOPS = 3
MAX_RECORDS = 3
WINDOW = timedelta(minutes=5)
ALGORITHM = 'declared_downstream_exposure_v1'


def require_local():
    if (not settings.OPSHUB_BLAST_RADIUS_ENABLED or not settings.OPSHUB_RAG_GRAPH_ENABLED
            or not settings.OPSHUB_CONTROLLED_WORKFLOW_ENABLED
            or not settings.OPSHUB_DJANGO_UI_ENABLED or os.getenv('OPSHUB_WORKSPACE_ID')):
        raise ValueError('Enable local controlled blast radius and declared graph configuration.')


def downstream(graph, root):
    """Full bounded configured graph traversal; paths follow failure-exposure direction.

    For a depends_on edge consumer -> dependency, traverse dependency ->
    consumer. Cycles never count the root again. Lexical tie-breaking.
    """
    if root not in graph.nodes:
        raise ValueError('Unknown graph root.')
    reverse = {}
    for consumer,dependency in graph.edges:
        reverse.setdefault(dependency,[]).append(consumer)
    paths = {root:(root,)}
    queue = deque([root])
    while queue:
        dependency = queue.popleft()
        for consumer in sorted(reverse.get(dependency,())):
            if consumer not in paths:
                paths[consumer] = paths[dependency]+(consumer,)
                queue.append(consumer)
    return paths


def _ledger(source, resource, now):
    # Separate independent incident ledger records from ML-derived advisories.
    # Neither a recorded active state nor its freshness is a live health check.
    qs = _rows().filter(source=source,resource=resource,linked=False,marked=False,
        first_seen__lte=F('last_seen'),last_seen__lte=now)
    rows = list(qs.order_by('-last_seen','pk')[:MAX_RECORDS+1])
    evidence = [{'incident_id':row.pk,'severity':row.severity,'status':row.status,
        'last_seen':stamp(row.last_seen),'recent':row.last_seen>=now-WINDOW}
        for row in rows[:MAX_RECORDS]]
    return {'state':'recent_active_record' if any(r['recent'] for r in evidence)
        else 'older_active_record' if evidence else 'no_qualifying_active_record',
        'records':evidence,'truncated':len(rows)>MAX_RECORDS}


def analyze(incident_id, *, now=None):
    require_local()
    if type(incident_id) is not int or not 1<=incident_id<2**63:
        raise ValueError('Invalid incident ID.')
    now=now or timezone.now()
    stamp(now)
    incident=_rows().filter(pk=incident_id).first()
    if (incident is None or not valid_resource(incident.resource)
            or not incident.first_seen<=incident.last_seen<=now):
        raise ValueError('No eligible active incident with a valid observation time.')
    graph=parse_graph(settings.OPSHUB_RAG_GRAPH_JSON)
    root=graph.targets.get((incident.source,incident.resource))
    # Digest the topology and identity mapping, not runbook bindings.
    topology=json.dumps({'targets':sorted((s,r,n) for (s,r),n in graph.targets.items()),
        'edges':graph.edges},ensure_ascii=True,separators=(',',':'))
    result={'schema_version':1,'algorithm':ALGORITHM,'generated_at':stamp(now),
        'incident_id':incident.pk,'root':root,'root_lane':'advisory' if incident.marked or incident.linked else 'incident',
        'topology_sha256':hashlib.sha256(topology.encode()).hexdigest(),
        'status':'unmapped','declared_downstream_count':None,'returned_downstream_count':0,
        'omitted_downstream_count':None,'nodes':[],
        'remediation_assessment':'unknown','execution_authorized':False,
        'note':'Configured exposure only. Active ledger records are not proof of propagation or live health. Missing edges or records do not prove isolation. Never authorizes a change.'}
    if root is None:
        return result
    paths=downstream(graph,root)
    selected=[(node,path) for node,path in paths.items() if node!=root and len(path)-1<=MAX_HOPS][:MAX_RETURNED]
    identities={node:key for key,node in graph.targets.items()}
    nodes=[]
    for node,path in selected:
        source,resource=identities[node]
        nodes.append({'node':node,'path':list(path),'hops':len(path)-1,
            'relationship':'declared_downstream_dependent',
            'ledger':_ledger(source,resource,now)})
    total=len(paths)-1
    result.update(status='mapped',declared_downstream_count=total,
        returned_downstream_count=len(nodes),omitted_downstream_count=total-len(nodes),
        nodes=nodes,remediation_assessment='declared_dependents_require_review' if total else 'unknown_no_declared_dependents')
    return result
