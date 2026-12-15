"""Read-only, exact incident-scoped ML context for controlled diagnostics."""
from datetime import datetime
import json

from django.conf import settings
from django.utils import timezone

from apps.incidents.models import MLSignalRecord
from apps.incidents.prioritization import _fresh_ml, _rows, _score, POLICY, WINDOW
from apps.incidents.signal_correlation import _events, correlate
from apps.incidents.signals import stamp, valid_resource
from .workflow import enabled, proposer, incident_scope

MAX_SIGNALS = 8
MAX_ASSOCIATIONS = 6
MAX_PACKET_CHARS = 12000


def authorized(job, actor):
    return (settings.OPSHUB_ML_DIAGNOSTICS_ENABLED and settings.OPSHUB_ML_INCIDENT_ENABLED
        and enabled() and proposer(actor) and actor.pk == job.owner_id and job.incident_id
        and actor.has_perms(['incidents.view_incident','incidents.view_mlsignalrecord']))


def _correlations(row, now):
    anchor = _events().filter(incident_id=row.pk,
        created_at__range=(now-WINDOW,now)).order_by('-created_at','-pk').first()
    if anchor is None:
        return {'status':'no_recent_anchor','associations':[],'truncated':False}
    report = correlate(event_id=anchor.pk,seconds=int(WINDOW.total_seconds()),
        include_dependencies=settings.OPSHUB_RAG_GRAPH_ENABLED,now=now)
    candidates = []
    seen = set()
    truncated = report['graph_truncated']
    for group in report['groups']:
        truncated |= (group['coverage']['events_truncated'] or group['coverage']['ml_truncated']
            or bool(group['coverage']['skipped']))
        for item in group['evidence']:
            if datetime.fromisoformat(item['observed_at']) < now-WINDOW:
                continue
            # Historical ML: one representative per sample, not another
            # independent vote from a different detector on the same sample.
            key = item.get('observation_group',item['signal_id'])
            if key in seen:
                continue
            seen.add(key)
            entry = {k:item[k] for k in ('signal_id','kind','category','observed_at','lag_seconds')}
            entry.update(relationship=group['relationship'],path=group['path'])
            if item['kind']=='incident_event':
                entry.update(event_id=item['provenance']['event_id'],
                    incident_id=item['provenance']['incident_id'])
            else:
                entry.update(observation_group=item['observation_group'],
                    review_state=item['review_state'],expired_at_analysis=item['expired_at_analysis'])
            candidates.append(entry)
    candidates.sort(key=lambda item:(item['lag_seconds'],item['signal_id']))
    return {'status':report['status'],'anchor_event_id':anchor.pk,
        'graph_status':report['graph_status'],'associations':candidates[:MAX_ASSOCIATIONS],
        'truncated':bool(truncated or len(candidates)>MAX_ASSOCIATIONS)}


def retrieve(job, actor, now=None):
    if not authorized(job,actor):
        return None
    now=now or timezone.now()
    row=_rows().filter(pk=job.incident_id).first()
    if (row is None or not valid_resource(row.resource)
            or incident_scope(row)!=incident_scope(job.incident) or row.status!=job.incident.status):
        return {'schema_version':1,'status':'scope_unavailable','execution_authorized':False}
    if not row.first_seen <= row.last_seen <= now:
        return {'schema_version':1,'status':'invalid_timestamp','execution_authorized':False}
    advisory=row.marked or row.linked
    fresh,coverage=({}, {'ml_status':'not_applicable'})
    if row.source=='docker':
        fresh,coverage=_fresh_ml(now,row.resource,include_values=True)
    items=[s for s in fresh.get(row.resource,[])
        if datetime.fromisoformat(s['observed_at'])>=row.first_seen]
    if advisory:
        # Advisory evidence is limited to its explicitly linked reviewed
        # records. Other positive samples cannot corroborate its promotion.
        linked=set(MLSignalRecord.objects.filter(incident_id=row.pk,state='promoted',
            pk__in=[s['signal_id'] for s in items])
            .values_list('pk',flat=True))
        items=[s for s in items if s['signal_id'] in linked]
    signal_fields=('signal_id','kind','category','metric','unit','observed_at','expires_at',
        'review_state','observation_group','values')
    packet={'schema_version':1,'status':'available','generated_at':stamp(now),
        'incident_id':row.pk,'lane':'advisory' if advisory else 'incident',
        'current_ml':[ {k:s[k] for k in signal_fields} for s in items[:MAX_SIGNALS]],
        'ml_coverage':coverage,'ml_truncated':len(items)>MAX_SIGNALS,
        'priority':None,'correlation':{'status':'not_applicable','associations':[],'truncated':False},
        'execution_authorized':False}
    if not advisory:
        # Calculate the same per-incident policy without fleet-wide candidate
        # selection. No rank is assigned; it is not a global queue position.
        score=_score(row,now,fresh,settings.OPSHUB_RAG_GRAPH_ENABLED)
        packet['priority']={'policy':POLICY,'score':score['score'],'components':score['components'],
            'graph_status':score['graph_status'],'correlation_truncated':score['correlation_truncated']}
        packet['correlation']=_correlations(row,now)
    # Never truncate JSON or a signal mid-field. A bounded overflow is an
    # explicit unavailable status rather than partial misleading evidence.
    if len(json.dumps(packet,ensure_ascii=True,allow_nan=False))>MAX_PACKET_CHARS:
        return {'schema_version':1,'status':'budget_exceeded','execution_authorized':False}
    return packet
