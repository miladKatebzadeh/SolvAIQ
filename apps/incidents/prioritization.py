"""Explainable, read-only incident triage policy, not a probability model."""
from datetime import datetime, timedelta

from django.conf import settings
from django.db.models import BooleanField, Case, Exists, IntegerField, OuterRef, Value, When
from django.utils import timezone

from .ml_signal_review import require_local
from .models import Incident, MLSignalRecord
from .signal_correlation import _events, _ml_projection, correlate
from .signals import MAX_AGE, preview, stamp, valid_resource

POLICY = 'incident_triage_v1'
MAX_INCIDENTS = 20
MAX_ADVISORIES = 20
WINDOW = timedelta(minutes=5)
BASE = {'critical':76,'high':51,'medium':26,'low':1}
ACTIVE = ('open','acknowledged','investigating')
DETECTORS = frozenset(('z_score','ewma','isolation_forest'))


def _rows():
    return Incident.objects.filter(status__in=ACTIVE, severity__in=BASE,
        source__in=Incident.Source.values).annotate(
        linked=Exists(MLSignalRecord.objects.filter(incident_id=OuterRef('pk'))),
        marked=Case(When(metadata__ml_advisory=True,then=Value(True)),
            default=Value(False),output_field=BooleanField()),
        base_priority=Case(*(When(severity=key,then=Value(value))
            for key,value in BASE.items()),default=Value(0),output_field=IntegerField())
    ).only('id','source','resource','status','severity','first_seen','last_seen','occurrence_count')


def _fresh_ml(now, resource, *, include_values=False):
    """Captured, unexpired observations that still match the current preview.

    No raw scores enter the priority policy. Pending records are not reviewed
    confirmation, and two detectors on the same sample do not add two bonuses.
    """
    report=preview(source='docker',resource=resource,now=now,hours=1)
    current={s['signal_id']:s for s in report['signals'] if s['kind']!='incident_event'}
    rows=MLSignalRecord.objects.filter(pk__in=current,
        state__in=('pending','promoted'),expires_at__gt=now,captured_at__lte=now)
    by_resource={}
    for row in rows:
        if row.snapshot!=current[row.pk]:
            continue
        projected=_ml_projection(row,now)
        if projected is not None and not projected['expired_at_analysis']:
            if include_values:
                # The values are from the typed, current producer projection,
                # not arbitrary stored snapshot fields.
                projected['values'] = current[row.pk]['values']
                projected['unit'] = current[row.pk]['unit']
            by_resource.setdefault(row.resource,[]).append(projected)
    for items in by_resource.values():
        items.sort(key=lambda x:x['signal_id'])
    return by_resource,report['coverage']


def _dependency_events(incident, now):
    # Only a recent observed event belonging to the incident can anchor this
    # bonus. Old or ML-generated incident events cannot be used.
    anchor=_events().filter(incident_id=incident.pk,
        created_at__range=(now-WINDOW,now)).order_by('-created_at','-pk').first()
    if anchor is None:
        return [],'no_recent_anchor',False
    report=correlate(event_id=anchor.pk,seconds=int(WINDOW.total_seconds()),
        include_dependencies=True,now=now)
    associations=[]
    truncated=report['graph_truncated']
    for group in report['groups']:
        truncated |= group['coverage']['events_truncated'] or group['coverage']['ml_truncated']
        if group['relationship']!='declared_dependency':
            continue
        # One event per upstream resource. The event must also be recent
        # relative to analysis time (not merely relative to the anchor).
        event=next((item for item in group['evidence']
            if item['kind']=='incident_event'
            and datetime.fromisoformat(item['observed_at'])>=now-WINDOW),None)
        if event is not None:
            associations.append({'path':group['path'],'event_id':event['provenance']['event_id'],
                'incident_id':event['provenance']['incident_id']})
    return associations,report['graph_status'],bool(truncated)


def _identity(row):
    return {'incident_id':row.pk,'source':row.source,'resource':row.resource,
        'status':row.status,'severity':row.severity,'last_seen':stamp(row.last_seen)}


def _score(row, now, fresh, include_dependencies):
    recent = now-WINDOW <= row.last_seen <= now
    timestamps_valid = row.first_seen <= row.last_seen <= now
    # Ledger recurrence is lifetime occurrence count, not recent outage count.
    recurrence=2*min(3,max(0,row.occurrence_count-1))
    items=[s for s in fresh.get(row.resource,[]) if row.source=='docker' and timestamps_valid
        and datetime.fromisoformat(s['observed_at'])>=row.first_seen]
    detectors=[s for s in items if s['kind'] in DETECTORS]
    associations,status,truncated=([], 'disabled',False)
    if include_dependencies:
        associations,status,truncated=_dependency_events(row,now) if timestamps_valid else ([], 'invalid_timestamp',False)
    parts={'severity':BASE[row.severity],'recent_ledger_update':6 if recent and timestamps_valid else 0,
        'recurrence':recurrence,'fresh_ml_detector':6 if detectors else 0,
        'recent_dependency_events':2*min(3,len(associations))}
    return _identity(row) | {
        'lane':'incident','score':sum(parts.values()),'components':parts,
        'occurrence_count':row.occurrence_count,
        'ledger_freshness':'invalid' if not timestamps_valid else 'recent' if recent else 'older',
        'ml_context':[{'signal_id':s['signal_id'],'kind':s['kind'],
            'review_state':s['review_state'],'observation_group':s['observation_group']}
            for s in items],
        'ml_observation_count':len({s['observation_group'] for s in detectors}),
        'dependency_events':associations,'graph_status':status,'correlation_truncated':truncated,
        'execution_authorized':False}


def prioritize(*, source=None, resource=None, include_dependencies=False, now=None):
    require_local()
    if (source is not None and source not in Incident.Source.values
            or resource is not None and not valid_resource(resource)
            or type(include_dependencies) is not bool):
        raise ValueError('Invalid prioritization scope.')
    if include_dependencies and not settings.OPSHUB_RAG_GRAPH_ENABLED:
        raise ValueError('Enable the declared dependency graph before requesting topology context.')
    now=now or timezone.now()
    stamp(now)
    rows=_rows()
    if source:
        rows=rows.filter(source=source)
    if resource:
        rows=rows.filter(resource=resource)
    incidents=list(rows.filter(linked=False,marked=False).order_by(
        '-base_priority','-last_seen','pk')[:MAX_INCIDENTS+1])
    advisories=list(rows.exclude(linked=False,marked=False).order_by(
        '-last_seen','pk')[:MAX_ADVISORIES+1])
    fresh,coverage=({},None)
    if source in (None,'docker') and any(row.source=='docker' for row in incidents[:MAX_INCIDENTS]):
        fresh,coverage=_fresh_ml(now,resource)
    ranked=[_score(row,now,fresh,include_dependencies) for row in incidents[:MAX_INCIDENTS]]
    ranked.sort(key=lambda row:(-row['score'],row['ledger_freshness']!='recent',
        -datetime.fromisoformat(row['last_seen']).timestamp(),row['incident_id']))
    for rank,row in enumerate(ranked,1):
        row['rank']=rank
    return {'schema_version':1,'policy':POLICY,'generated_at':stamp(now),
        'incidents':ranked,'advisories':[_identity(row) | {'lane':'advisory','score':None,
            'execution_authorized':False} for row in advisories[:MAX_ADVISORIES]],
        'coverage':{'incident_pool_truncated':len(incidents)>MAX_INCIDENTS,
            'advisory_pool_truncated':len(advisories)>MAX_ADVISORIES,
            'ml_preview':coverage,'dependencies_requested':include_dependencies},
        'execution_authorized':False,
        'note':'Within-severity triage only, not a probability, SLO, health claim or remediation authorization. Advisory queue is separate. Missing evidence is not proof of normal operation.'}
