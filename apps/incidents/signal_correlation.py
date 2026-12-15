"""Read-only correlation of captured ML observations and actual incident events.

The result is a bounded association report, not a causal or severity model.
"""
from datetime import timedelta
import hashlib
import json

from django.conf import settings
from django.db.models import BooleanField, Case, Exists, OuterRef, Value, When
from django.utils import timezone

from .ml_signal_review import require_local, SID
from .models import IncidentEvent, MLSignalRecord
from .signals import EVENT_TYPES, KINDS, METRICS, VERSION, _signal, incident_signal, stamp, valid_resource

MAX_PER_CHANNEL = 10
MAX_SECONDS = 3600
STATE = MLSignalRecord.State


def _events():
    # An ML promotion is not independent observed evidence. Exclude both the
    # marker and the durable relation, even if one of them was removed.
    return IncidentEvent.objects.filter(event_type__in=EVENT_TYPES).annotate(
        ml_link=Exists(MLSignalRecord.objects.filter(incident_id=OuterRef('incident_id'))),
        advisory=Case(When(incident__metadata__ml_advisory=True, then=Value(True)),
                      default=Value(False), output_field=BooleanField())
    ).filter(ml_link=False, advisory=False).select_related('incident').only(
        'id','created_at','event_type','incident__id','incident__source','incident__resource')


def _ml_projection(row, now):
    """Verify the v1 identity and project only enumerated fields.

    No arbitrary snapshot values, logs, notes or producer payloads are copied.
    The identity hash is not a signature or a digest of the score values.
    """
    data = row.snapshot
    if (row.state not in (STATE.PENDING, STATE.PROMOTED)
            or not isinstance(data, dict) or row.captured_at > now
            or row.observed_at > row.captured_at or row.expires_at <= row.observed_at
            or row.kind not in KINDS or row.kind == 'incident_event'
            or not valid_resource(row.resource)):
        return None
    origin = data.get('provenance')
    if not isinstance(origin, dict) or set(origin) != {'baseline_resource','lifetime_sha256'}:
        return None
    lifetime = origin['lifetime_sha256']
    if (origin['baseline_resource'] != row.resource or not isinstance(lifetime,str)
            or not SID.fullmatch(lifetime)):
        return None
    metric = data.get('metric')
    if (row.kind == 'isolation_forest' and metric is not None
            or row.kind != 'isolation_forest' and metric not in METRICS):
        return None
    expected = _signal(source='docker', resource=row.resource, kind=row.kind,
        observed_at=row.observed_at, expires_at=row.expires_at,
        origin={'baseline_resource':row.resource,'lifetime_sha256':lifetime}, metric=metric)
    if row.pk != expected['signal_id'] or any(
            data.get(k) != v for k,v in expected.items() if k != 'values'):
        return None
    if data.get('execution_authorized') is not False or type(data.get('schema_version')) is not int:
        return None
    # Same resource, lifetime and observation is one ML observation even if
    # multiple algorithms (or metrics) flagged it.
    group = hashlib.sha256(json.dumps([row.resource,lifetime,expected['observed_at']],
        ensure_ascii=True,separators=(',',':')).encode()).hexdigest()
    return {k:expected[k] for k in ('signal_id','source','resource','kind','producer',
        'category','metric','observed_at','expires_at','provenance')} | {
        'observation_group':group,'review_state':row.state,
        'expired_at_analysis':row.expires_at <= now,'advisory_incident_id':row.incident_id}


def _event_projection(event):
    signal = incident_signal(event)
    if signal is None:
        return None
    return {k:signal[k] for k in ('signal_id','source','resource','kind','producer',
        'category','observed_at','provenance')} | {'event_type':event.event_type}


def _targets(source, resource, include_dependencies):
    targets = [(source,resource,[])]
    status = 'disabled'
    truncated = False
    if include_dependencies:
        if not settings.OPSHUB_RAG_GRAPH_ENABLED:
            raise ValueError('Enable the declared graph before requesting dependencies.')
        from apps.knowledge.graph_retrieval import MAX_HOPS, parse_graph, traverse
        graph = parse_graph(settings.OPSHUB_RAG_GRAPH_JSON)
        root = graph.targets.get((source,resource))
        status = 'unmapped'
        if root is not None:
            paths,_ = traverse(graph,root)
            status = 'mapped'
            targets = [(source,resource,[root])]
            identities = {node:key for key,node in graph.targets.items()}
            targets.extend((*identities[node],list(path)) for node,path in paths.items() if node != root)
            truncated = any(left in paths and len(paths[left]) <= MAX_HOPS and right not in paths
                            for left,right in graph.edges)
    return targets,status,truncated


def correlate(*, event_id=None, signal_id=None, seconds=300, include_dependencies=False, now=None):
    require_local()
    if ((event_id is None) == (signal_id is None)
            or type(seconds) is not int or not 1 <= seconds <= MAX_SECONDS
            or type(include_dependencies) is not bool
            or event_id is not None and (type(event_id) is not int or not 1 <= event_id < 2**63)
            or signal_id is not None and (not isinstance(signal_id,str) or not SID.fullmatch(signal_id))):
        raise ValueError('Choose one event or signal ID and a window of 1..3600 seconds.')
    now = now or timezone.now()
    stamp(now)
    events = _events()
    ml = MLSignalRecord.objects.filter(state__in=(STATE.PENDING,STATE.PROMOTED),
        captured_at__lte=now)
    if event_id is not None:
        row = events.filter(pk=event_id,created_at__lte=now).first()
        anchor = _event_projection(row) if row else None
        end = row.created_at if row else None
    else:
        row = ml.filter(pk=signal_id,observed_at__lte=now).first()
        anchor = _ml_projection(row,now) if row else None
        end = row.observed_at if row else None
    if anchor is None:
        raise ValueError('Anchor is unavailable, invalid, dismissed or an ML advisory event.')
    start = end-timedelta(seconds=seconds)
    targets,graph_status,graph_truncated = _targets(anchor['source'],anchor['resource'],include_dependencies)
    groups = []
    for i,(source,resource,path) in enumerate(targets):
        event_rows = events.filter(incident__source=source,incident__resource=resource,
            created_at__range=(start,end))
        if event_id is not None:
            event_rows = event_rows.exclude(pk=event_id)
        event_rows = list(event_rows.order_by('-created_at','-pk')[:MAX_PER_CHANNEL+1])
        ml_rows = []
        if source == 'docker':
            candidates = ml.filter(resource=resource,observed_at__range=(start,end))
            if signal_id is not None:
                candidates = candidates.exclude(pk=signal_id)
            ml_rows = list(candidates.order_by('-observed_at','signal_id')[:MAX_PER_CHANNEL+1])
        evidence = []
        skipped = 0
        for rows,project,attr in ((event_rows,_event_projection,'created_at'),
                (ml_rows,lambda r:_ml_projection(r,now),'observed_at')):
            for candidate in rows[:MAX_PER_CHANNEL]:
                item = project(candidate)
                if item is None:
                    skipped += 1
                    continue
                # Do not silently correlate a previous lifetime of the root
                # container with an ML anchor on a new lifetime.
                if (i == 0 and signal_id is not None and 'observation_group' in item
                        and item['provenance']['lifetime_sha256'] != anchor['provenance']['lifetime_sha256']):
                    skipped += 1
                    continue
                item['lag_seconds'] = (end-getattr(candidate,attr)).total_seconds()
                item['same_observation_as_anchor'] = ('observation_group' in item
                    and item['observation_group'] == anchor.get('observation_group'))
                evidence.append(item)
        evidence.sort(key=lambda x:(x['lag_seconds'],x['signal_id']))
        groups.append({'source':source,'resource':resource,'relationship':'same_resource' if i==0 else 'declared_dependency',
            'path':path,'hops':max(0,len(path)-1),
            'event_count':sum(x['kind']=='incident_event' for x in evidence),
            'ml_signal_count':sum('observation_group' in x for x in evidence),
            'ml_observation_count':len({x['observation_group'] for x in evidence if 'observation_group' in x}),
            'coverage':{'events_truncated':len(event_rows)>MAX_PER_CHANNEL,
                'ml_truncated':len(ml_rows)>MAX_PER_CHANNEL,'skipped':skipped},
            'evidence':evidence})
    return {'schema_version':1,'algorithm':'typed_temporal_dependency_v1',
        'generated_at':stamp(now),'anchor':anchor,'window_seconds':seconds,
        'window_start':stamp(start),'window_end':stamp(end),
        'graph_status':graph_status,'graph_truncated':graph_truncated,
        'status':'matched' if any(g['evidence'] for g in groups) else 'no_match',
        'groups':groups,'execution_authorized':False,
        'note':'Temporal association only; current review state and graph at analysis time. Historical or expired ML is not live evidence; detector channels are not independent observations. No causal inference, recovery claim or action authorization.'}
