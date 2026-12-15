"""Versioned, read-only signal contract. Signals are not incident decisions."""
from datetime import datetime, timedelta, timezone as utc
import hashlib
import json
import math
import os

from django.conf import settings
from django.utils import timezone

from apps.collector.models import DockerBaseline, DockerMetric, SourceHeartbeat
from .models import Incident, IncidentEvent

VERSION = 1
MAX_EVENTS = 100
MAX_BASELINES = 50
MAX_AGE = timedelta(minutes=5)
EVENT_TYPES = ('created', 'occurrence', 'reopened')
METRICS = ('cpu_percent', 'mem_usage_mb')
UNITS = {'cpu_percent': 'percent', 'mem_usage_mb': 'MiB'}
KINDS = {
    'incident_event': ('incident_ledger', 'observed_event'),
    'z_score': ('statistical_v1', 'detector'),
    'ewma': ('statistical_v1', 'detector'),
    'isolation_forest': ('isolation_forest_v1', 'detector'),
    'predictive_threshold': ('theil_sen_v1', 'prediction'),
    'input_drift': ('ks_v1', 'distribution_shift'),
}


def number(value, lo=-1e15, hi=1e15):
    return type(value) in (int, float) and lo <= value <= hi and math.isfinite(value)


def stamp(value):
    if not isinstance(value, datetime) or not timezone.is_aware(value):
        raise ValueError('An aware observation timestamp is required.')
    return value.astimezone(utc.utc).isoformat(timespec='microseconds')


def valid_resource(resource):
    return (isinstance(resource, str) and 0 < len(resource) <= 255
        and resource == resource.strip() and all(ord(c)>=32 and ord(c)!=127 for c in resource))


def _signal(*, source, resource, kind, observed_at, origin, metric=None,
            expires_at=None, values=None):
    if source not in Incident.Source.values or not valid_resource(resource) or kind not in KINDS:
        raise ValueError('Invalid signal identity.')
    producer, category = KINDS[kind]
    observed = stamp(observed_at)
    expires = stamp(expires_at) if expires_at is not None else None
    # Stable, versioned identity; observation and detector channel identify a
    # signal independently of read time. No raw container ID is exported.
    identity = [VERSION, source, resource, kind, metric, observed, origin]
    sid = hashlib.sha256(json.dumps(identity, ensure_ascii=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    return {'schema_version': VERSION, 'signal_id': sid, 'source': source,
        'resource': resource, 'kind': kind, 'producer': producer, 'category': category,
        'metric': metric, 'unit': UNITS.get(metric), 'observed_at': observed,
        'expires_at': expires, 'provenance': origin, 'values': values or {},
        'execution_authorized': False}


def incident_signal(event):
    """Historical event, NOT a claim the incident is currently active."""
    if event.event_type not in EVENT_TYPES:
        return None
    incident = event.incident
    if incident.source not in Incident.Source.values or not valid_resource(incident.resource):
        return None
    return _signal(source=incident.source, resource=incident.resource,
        kind='incident_event', observed_at=event.created_at,
        origin={'incident_id': incident.pk, 'event_id': event.pk},
        values={'event_type': event.event_type})


def baseline_signals(row, now, *, flags, limits, horizon):
    """Project typed positive ML signals; caller checks fleet freshness."""
    if (not flags.get('statistical') or not valid_resource(row.container_name)
            or not timezone.is_aware(row.observed_at) or not timezone.is_aware(now)
            or not 0 <= (now-row.observed_at).total_seconds() < MAX_AGE.total_seconds()
            or not isinstance(row.identity, str) or not 0 < len(row.identity)<=128
            or not isinstance(row.result,dict)):
        return []
    origin = {'baseline_resource': row.container_name,
        'lifetime_sha256': hashlib.sha256(row.identity.encode()).hexdigest()}
    result = row.result
    expires = row.observed_at + MAX_AGE
    signals = []
    def add(kind, metric, values, until=expires):
        signals.append(_signal(source='docker',resource=row.container_name,kind=kind,
            metric=metric,observed_at=row.observed_at,expires_at=until,
            origin=origin,values=values))

    metrics = result.get('metrics')
    if result.get('status') == 'anomaly' and isinstance(metrics,dict):
        for key in METRICS:
            data = metrics.get(key)
            if not isinstance(data,dict) or not number(data.get('value'),0):
                continue
            for kind, field, flag in (('z_score','z_score','spike'),('ewma','ewma_score','shift')):
                score = data.get(field)
                if data.get(flag) is True and number(score) and abs(score)>=3:
                    add(kind,key,{'score':score,'threshold':3,'value':data['value']})

    forest = result.get('isolation_forest')
    if flags.get('forest') and isinstance(forest,dict) and forest.get('status')=='anomaly':
        score,threshold = forest.get('score'),forest.get('threshold')
        if number(score,0,1) and number(threshold,0,1) and threshold>0 and score>=threshold:
            add('isolation_forest',None,{'score':score,'threshold':threshold})

    drift = result.get('drift')
    if flags.get('drift') and isinstance(drift,dict) and drift.get('status')=='ready':
        threshold = drift.get('threshold')
        metrics = drift.get('metrics')
        if number(threshold,0,1) and threshold>0 and isinstance(metrics,dict):
            for key in METRICS:
                data = metrics.get(key)
                if (isinstance(data,dict) and data.get('flagged') is True
                        and number(data.get('ks'),0,1) and data['ks']>=threshold
                        and number(data.get('mean_change'))):
                    add('input_drift',key,{'score':data['ks'],'threshold':threshold,
                        'mean_change':data['mean_change']})

    alerts = result.get('predictive_alerts')
    if flags.get('forecast') and flags.get('predictive') and isinstance(alerts,dict):
        for key in METRICS:
            data = alerts.get(key)
            limit = limits.get(key)
            if not isinstance(data,dict) or data.get('status')!='active' or not number(limit,0) or limit<=0:
                continue
            if (data.get('limit')!=limit or type(data.get('horizon_seconds')) is not int
                    or data['horizon_seconds']!=horizon or not 1<=horizon<=3600
                    or not all(number(data.get(k),0) for k in ('latest','predicted','crossing_at','expires_at','since'))
                    or not data['latest']<limit<=data['predicted']
                    or not data['since']<=row.observed_at.timestamp()<data['crossing_at']
                    or not now.timestamp()<data['expires_at']<=data['crossing_at']
                    or data['crossing_at']>row.observed_at.timestamp()+horizon):
                continue
            until = datetime.fromtimestamp(min(data['expires_at'],expires.timestamp()),utc.utc)
            add('predictive_threshold',key,{'latest':data['latest'],'predicted':data['predicted'],
                'limit':limit,'horizon_seconds':horizon,
                'crossing_at':stamp(datetime.fromtimestamp(data['crossing_at'],utc.utc))},until)
    return signals


def preview(*, source=None, resource=None, hours=24, now=None):
    """Bounded local preview of recent event records and latest ML outputs."""
    if os.getenv('OPSHUB_WORKSPACE_ID'):
        raise ValueError('Signal preview is local only.')
    if (source is not None and source not in Incident.Source.values
            or resource is not None and not valid_resource(resource)
            or type(hours) is not int or not 1<=hours<=168):
        raise ValueError('Invalid signal preview scope.')
    now = now or timezone.now()
    stamp(now)
    events = IncidentEvent.objects.filter(event_type__in=EVENT_TYPES,
        created_at__range=(now-timedelta(hours=hours),now)).select_related('incident').only(
        'id','event_type','created_at','incident__id','incident__source','incident__resource')
    if source:
        events = events.filter(incident__source=source)
    if resource:
        events = events.filter(incident__resource=resource)
    rows = list(events.order_by('-created_at','-pk')[:MAX_EVENTS+1])
    signals = [s for e in rows[:MAX_EVENTS] if (s:=incident_signal(e)) is not None]
    flags = {key: getattr(settings, 'OPSHUB_'+flag+'_ENABLED',False) for key,flag in (
        ('statistical','STATISTICAL_ANOMALY'),('forest','ISOLATION_FOREST'),
        ('forecast','FORECAST'),('predictive','PREDICTIVE_ALERTS'),('drift','DRIFT'))}
    coverage = {'incident_events_truncated':len(rows)>MAX_EVENTS,
        'baseline_rows_truncated':False,'fleet_metric_rows_truncated':False,
        'ml_status':'disabled','baseline_rows_examined':0}
    if flags['statistical'] and source in (None,'docker'):
        coverage['ml_status']='no_fresh_fleet'
        heartbeat = SourceHeartbeat.objects.filter(source='docker').values_list('last_success',flat=True).first()
        if heartbeat and now-MAX_AGE < heartbeat <= now:
            coverage['ml_status']='fresh_fleet_snapshot'
            baselines = DockerBaseline.objects.filter(observed_at=heartbeat)
            if resource:
                baselines = baselines.filter(container_name=resource)
            base = list(baselines.defer('history').order_by('container_name')[:MAX_BASELINES+1])
            coverage['baseline_rows_truncated']=len(base)>MAX_BASELINES
            coverage['baseline_rows_examined']=min(len(base),MAX_BASELINES)
            # Collector persists the fleet snapshot before optional analysis.
            # Require a unique running latest-fleet metric and matching restart
            # count. DockerMetric has no container ID; not a full lifetime check.
            names=[row.container_name for row in base[:MAX_BASELINES]]
            by_name={}
            metric_rows=list(DockerMetric.objects.filter(timestamp=heartbeat,
                container_name__in=names).order_by('pk').values_list(
                    'container_name','status','restart_count')[:MAX_BASELINES*2+1])
            if len(metric_rows)>MAX_BASELINES*2:
                # An incomplete duplicate check cannot establish uniqueness.
                coverage['fleet_metric_rows_truncated']=True
                coverage['ml_status']='ambiguous_fleet_snapshot'
                base=[]
            for name,status,count in metric_rows:
                by_name.setdefault(name,[]).append((status,count))
            limits=getattr(settings,'OPSHUB_PREDICTIVE_LIMITS',{})
            horizon=getattr(settings,'OPSHUB_PREDICTIVE_SECONDS',60)
            for row in base[:MAX_BASELINES]:
                matched=by_name.get(row.container_name,[])
                if len(matched)!=1 or matched[0][0]!='running' or not row.identity.endswith(':'+str(matched[0][1])):
                    continue
                signals.extend(baseline_signals(row,now,flags=flags,
                    limits=limits.get(row.container_name,{}),horizon=horizon))
    elif source not in (None,'docker'):
        coverage['ml_status']='not_applicable'
    signals.sort(key=lambda s:(s['observed_at'],s['signal_id']),reverse=True)
    return {'schema_version':VERSION,'generated_at':stamp(now),'signals':signals,
        'coverage':coverage,'note':'Historical events, detector outputs and predictions are distinct. No signal authorizes execution or proves root cause.'}
