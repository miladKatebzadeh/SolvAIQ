"""Local operator review of durable ML signals. No automatic promotion."""
from datetime import datetime
import hashlib
import os
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from apps.collector.models import DockerBaseline, DockerMetric, SourceHeartbeat
from .models import Incident, IncidentEvent, MLSignalRecord
from .services import incident_fingerprint
from .signals import preview, baseline_signals, MAX_AGE, valid_resource

STATE = MLSignalRecord.State
PROMOTABLE = frozenset(('z_score','ewma','isolation_forest','predictive_threshold'))
ACTOR = 'local-signal-operator'
SID = re.compile(r'[a-f0-9]{64}\Z')


class ReviewError(ValueError):
    pass


def require_local(*, capture=False):
    if (os.getenv('OPSHUB_WORKSPACE_ID') or not settings.OPSHUB_ML_INCIDENT_ENABLED
            or not settings.OPSHUB_CONTROLLED_WORKFLOW_ENABLED
            or not settings.OPSHUB_DJANGO_UI_ENABLED
            or (capture and not settings.OPSHUB_STATISTICAL_ANOMALY_ENABLED)):
        raise ReviewError('Enable the local controlled ML incident review configuration.')


def projection(row, now=None):
    now = now or timezone.now()
    effective = 'expired' if row.state == STATE.PENDING and row.expires_at <= now else row.state
    return {'signal_id':row.signal_id,'state':row.state,'effective_state':effective,
        'incident_id':row.incident_id,'signal':row.snapshot}


def capture(resource=None):
    require_local(capture=True)
    report = preview(source='docker',resource=resource)
    count = 0
    with transaction.atomic():
        for signal in sorted(report['signals'],key=lambda item:item['signal_id']):
            if signal['category']=='observed_event':
                continue
            expires = datetime.fromisoformat(signal['expires_at'])
            if expires <= timezone.now():
                continue
            row,created = MLSignalRecord.objects.get_or_create(signal_id=signal['signal_id'],
                defaults={'resource':signal['resource'],'kind':signal['kind'],
                    'observed_at':datetime.fromisoformat(signal['observed_at']),
                    'expires_at':expires,'snapshot':signal})
            if row.snapshot != signal:
                raise ReviewError('Signal identity conflicts with an existing immutable snapshot.')
            count += int(created)
    return {'captured':count,'coverage':report['coverage']}


def list_records(resource=None):
    require_local()
    rows = MLSignalRecord.objects.all()
    if resource is not None:
        if not valid_resource(resource):
            raise ReviewError('Invalid resource.')
        rows = rows.filter(resource=resource)
    rows = list(rows.order_by('-observed_at','signal_id')[:101])
    now = timezone.now()
    return {'records':[projection(row,now) for row in rows[:100]],'truncated':len(rows)>100}


def _current(row):
    # Match the collector's lock ordering: metric -> heartbeat -> baseline.
    # This serializes normal collector writes on PostgreSQL. SQLite does not
    # provide these row locks; it is supported for local single-writer tests.
    metrics = list(DockerMetric.objects.select_for_update().filter(
        container_name=row.resource).order_by('pk').only(
        'id','container_name','timestamp','status','restart_count')[:2])
    heartbeat = SourceHeartbeat.objects.select_for_update().filter(source='docker').first()
    baseline = DockerBaseline.objects.select_for_update().filter(
        container_name=row.resource).defer('history').first()
    now = timezone.now()
    if (len(metrics)!=1 or heartbeat is None or baseline is None
            or not now-MAX_AGE < heartbeat.last_success <= now
            or heartbeat.last_success != row.observed_at
            or baseline.observed_at != row.observed_at
            or metrics[0].timestamp != row.observed_at or metrics[0].status != 'running'
            or not baseline.identity.endswith(':'+str(metrics[0].restart_count))
            or row.expires_at <= now):
        raise ReviewError('Signal is no longer current; capture a fresh observation.')
    flags = {key:getattr(settings,'OPSHUB_'+flag+'_ENABLED',False) for key,flag in (
        ('statistical','STATISTICAL_ANOMALY'),('forest','ISOLATION_FOREST'),
        ('forecast','FORECAST'),('predictive','PREDICTIVE_ALERTS'),('drift','DRIFT'))}
    signals = baseline_signals(baseline,now,flags=flags,
        limits=settings.OPSHUB_PREDICTIVE_LIMITS.get(row.resource,{}),
        horizon=settings.OPSHUB_PREDICTIVE_SECONDS)
    if not any(signal==row.snapshot for signal in signals):
        raise ReviewError('Signal no longer matches current detector output or configuration.')
    return now


def browser_actor(actor, action):
    """Re-read current authenticated staff and permissions inside the service."""
    if not settings.OPSHUB_INTELLIGENCE_DASHBOARD_ENABLED:
        raise PermissionDenied
    if action not in ('capture','promote','dismiss') or not actor.is_authenticated:
        raise PermissionDenied
    current = get_user_model().objects.filter(pk=actor.pk,is_active=True,is_staff=True).first()
    required = ['incidents.view_incident','incidents.view_mlsignalrecord']
    required += ['incidents.add_mlsignalrecord'] if action=='capture' else ['incidents.change_mlsignalrecord']
    if action=='promote':
        required += ['incidents.add_incident','incidents.change_incident']
    if current is None or not current.has_perms(required):
        raise PermissionDenied
    identity = 'user:'+str(current.pk)
    if len(identity)>160:
        raise PermissionDenied
    return identity


@transaction.atomic
def review(signal_id, action, *, actor=None):
    require_local()
    if not isinstance(signal_id,str) or not SID.fullmatch(signal_id) or action not in ('promote','dismiss'):
        raise ReviewError('Provide a valid signal ID and explicit decision.')
    identity = ACTOR if actor is None else browser_actor(actor,action)
    row = MLSignalRecord.objects.select_for_update().filter(pk=signal_id).first()
    if row is None:
        raise ReviewError('Signal not captured.')
    target = STATE.PROMOTED if action=='promote' else STATE.DISMISSED
    if row.state == target:
        return projection(row)
    if row.state != STATE.PENDING:
        raise ReviewError('A reviewed decision cannot be reversed.')
    if action=='dismiss':
        row.state=target
        row.decided_at=timezone.now()
        row.decision_actor=identity
        row.save(update_fields=['state','decided_at','decision_actor'])
        return projection(row)
    if row.kind not in PROMOTABLE:
        raise ReviewError('Distribution drift is advisory only and cannot be promoted.')
    now = _current(row)
    signal = row.snapshot
    # Separate condition from actual Docker failures and distinguish prediction
    # from detection. Exact resource hash avoids case-folding collisions.
    lifetime = signal['provenance']['lifetime_sha256']
    category = signal['category']
    exact = hashlib.sha256(row.resource.encode()).hexdigest()
    condition = f'ml_advisory_v1:{exact}:{lifetime}:{category}'
    fingerprint = incident_fingerprint('docker',row.resource,condition)
    title = 'ML predicted threshold advisory' if category=='prediction' else 'ML anomaly advisory'
    incident,created = Incident.objects.select_for_update().get_or_create(
        fingerprint=fingerprint,defaults={'source':'docker','resource':row.resource,
            'title':title,'description':'Operator-reviewed ML advisory; not a confirmed failure or authorization.',
            'severity':Incident.Severity.LOW,'first_seen':row.observed_at,'last_seen':row.observed_at,
            'metadata':{'ml_advisory':True,'category':category,'lifetime_sha256':lifetime},
            'last_occurrence_key':lifetime})
    if (incident.source!='docker' or incident.resource!=row.resource
            or not isinstance(incident.metadata,dict) or incident.metadata.get('ml_advisory') is not True
            or incident.metadata.get('category')!=category
            or incident.metadata.get('lifetime_sha256')!=lifetime):
        raise ReviewError('Existing incident does not match the advisory identity.')
    if incident.status==Incident.Status.RESOLVED:
        raise ReviewError('Advisory was closed; automatic reopening is prohibited.')
    # Never refresh an existing incident's state, severity, owner or occurrence
    # count for multiple detectors reporting the same container lifetime.
    if created:
        IncidentEvent.objects.create(incident=incident,event_type=IncidentEvent.EventType.CREATED,
            actor=identity,message=title,payload={'ml_advisory':True,'signal_id':row.pk})
    else:
        IncidentEvent.objects.create(incident=incident,event_type=IncidentEvent.EventType.HANDOFF,
            actor=identity,message='Additional reviewed ML signal linked.',
            payload={'ml_advisory':True,'signal_id':row.pk})
    row.state=target
    row.decided_at=now
    row.incident=incident
    row.decision_actor=identity
    row.save(update_fields=['state','decided_at','incident','decision_actor'])
    return projection(row,now)


@transaction.atomic
def close(incident_id):
    require_local()
    incident = Incident.objects.select_for_update().filter(pk=incident_id).first()
    if (incident is None or not isinstance(incident.metadata,dict)
            or incident.metadata.get('ml_advisory') is not True or not incident.ml_signals.exists()):
        raise ReviewError('Only linked ML advisories can be closed by this command.')
    if incident.status==Incident.Status.RESOLVED:
        return {'incident_id':incident.pk,'status':'resolved'}
    incident.status=Incident.Status.RESOLVED
    incident.resolved_at=timezone.now()
    incident.save(update_fields=['status','resolved_at','updated_at'])
    IncidentEvent.objects.create(incident=incident,event_type=IncidentEvent.EventType.RESOLVED,
        actor=ACTOR,message='Operator closed ML advisory; not telemetry-confirmed recovery.',
        payload={'ml_advisory':True,'closure':'administrative'})
    return {'incident_id':incident.pk,'status':'resolved'}
