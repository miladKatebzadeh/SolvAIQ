"""Local operator console over existing bounded AIOps services."""
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_safe, require_POST

from apps.incidents.models import Incident, MLSignalRecord
from apps.incidents.ml_signal_review import browser_actor, capture, review, require_local, PROMOTABLE, SID
from apps.incidents.prioritization import prioritize, _fresh_ml
from apps.incidents.signals import KINDS, valid_resource
from apps.incidents.blast_radius import analyze
from .ml_diagnostic_context import _correlations
from .models import DiagnosticJob
from .views import operator_view

MAX_SIGNALS = 50
MAX_JOBS = 10
VIEW_PERMS = ('incidents.view_incident','incidents.view_mlsignalrecord')


def allowed(request):
    if not settings.OPSHUB_INTELLIGENCE_DASHBOARD_ENABLED:
        raise Http404
    try:
        require_local()
    except ValueError:
        raise Http404 from None
    if not request.user.has_perms(VIEW_PERMS):
        raise PermissionDenied


def _scope(request):
    source=request.GET.get('source','')
    resource=request.GET.get('resource','')
    if source and source not in Incident.Source.values or resource and not valid_resource(resource):
        raise ValueError('Invalid source or exact resource.')
    return source or None, resource or None


def _queue(source,resource,now):
    if source not in (None,'docker'):
        return [],False,None
    # Display only known typed channels; do not render arbitrary stored JSON.
    rows=MLSignalRecord.objects.filter(kind__in=set(KINDS)-{'incident_event'},
        state__in=MLSignalRecord.State.values).defer('snapshot')
    if resource:
        rows=rows.filter(resource=resource)
    rows=list(rows.order_by('-observed_at','signal_id')[:MAX_SIGNALS+1])
    current,coverage=_fresh_ml(now,resource,include_values=True)
    by_id={s['signal_id']:s for items in current.values() for s in items}
    result=[]
    for row in rows[:MAX_SIGNALS]:
        if not valid_resource(row.resource) or not SID.fullmatch(row.pk):
            continue
        live=by_id.get(row.pk)
        effective='expired' if row.state=='pending' and row.expires_at<=now else row.state
        result.append({'id':row.pk,'resource':row.resource,'kind':row.kind,
            'category':KINDS[row.kind][1],'state':effective,'pending':row.state=='pending',
            'observed_at':row.observed_at,'expires_at':row.expires_at,
            'decision_actor':row.decision_actor,'incident_id':row.incident_id,
            'current':live,'can_promote':effective=='pending' and row.kind in PROMOTABLE and live is not None})
    return result,len(rows)>MAX_SIGNALS,coverage


def _jobs(user,source=None,resource=None,incident_id=None):
    if not user.has_perm('dashboard.add_diagnosticjob'):
        return []
    rows=DiagnosticJob.objects.filter(owner=user,incident__isnull=False)
    if source:
        rows=rows.filter(incident__source=source)
    if resource:
        rows=rows.filter(incident__resource=resource)
    if incident_id is not None:
        rows=rows.filter(incident_id=incident_id)
    return list(rows.only('id','incident_id','status','created_at','finished_at').order_by('-created_at','-pk')[:MAX_JOBS])


@operator_view
@require_safe
def intelligence(request):
    allowed(request)
    try:
        source,resource=_scope(request)
    except ValueError:
        return HttpResponseBadRequest('Invalid exact resource or source.')
    now=timezone.now()
    # Overview intentionally omits graph fanout scoring. On-demand detail
    # uses topology only for one incident.
    report=prioritize(source=source,resource=resource,now=now)
    signals,truncated,coverage=_queue(source,resource,now)
    return render(request,'dashboard/intelligence.html',{
        'report':report,'signals':signals,'signals_truncated':truncated,
        'signal_coverage':coverage,'jobs':_jobs(request.user,source,resource),
        'sources':Incident.Source.choices,'source':source or '','resource':resource or '',
        'can_capture':request.user.has_perm('incidents.add_mlsignalrecord') and settings.OPSHUB_STATISTICAL_ANOMALY_ENABLED,
        'can_review':request.user.has_perm('incidents.change_mlsignalrecord'),
        'can_promote':request.user.has_perms(['incidents.change_mlsignalrecord','incidents.add_incident','incidents.change_incident']),
    })


@operator_view
@require_safe
def intelligence_detail(request,pk):
    allowed(request)
    incident=get_object_or_404(Incident,pk=pk)
    now=timezone.now()
    advisory=(isinstance(incident.metadata,dict) and incident.metadata.get('ml_advisory') is True
        or incident.ml_signals.exists())
    correlation={'status':'not_applicable','associations':[]}
    radius=None
    error=False
    if incident.status!='resolved':
        try:
            if not advisory:
                correlation=_correlations(incident,now)
            if settings.OPSHUB_BLAST_RADIUS_ENABLED:
                radius=analyze(pk,now=now)
        except ValueError:
            # No raw configuration or provider exceptions exposed to browser.
            error=True
    return render(request,'dashboard/intelligence_detail.html',{
        'incident':incident,'advisory':advisory,'correlation':correlation,'radius':radius,
        'analysis_unavailable':error,'jobs':_jobs(request.user,incident_id=pk),'generated_at':now})


@operator_view
@require_POST
def intelligence_capture(request):
    allowed(request)
    browser_actor(request.user,'capture')
    if request.POST.get('confirm')!='yes':
        return HttpResponseBadRequest('Explicit capture confirmation required.')
    resource=request.POST.get('resource','') or None
    try:
        if resource is not None and not valid_resource(resource):
            raise ValueError
        result=capture(resource=resource)
    except ValueError:
        messages.warning(request,'Capture unavailable. Check collection settings and current observations.')
    else:
        messages.success(request,f"Captured {result['captured']} new signals. No incident was created.")
    return redirect('dashboard:intelligence')


@operator_view
@require_POST
def intelligence_review(request,signal_id):
    allowed(request)
    action=request.POST.get('action')
    if action not in ('promote','dismiss') or request.POST.get('confirm')!='yes' or not SID.fullmatch(signal_id):
        return HttpResponseBadRequest('Explicit valid signal decision required.')
    browser_actor(request.user,action)
    try:
        result=review(signal_id,action,actor=request.user)
    except ValueError:
        messages.warning(request,'Signal decision rejected. Refresh and verify current evidence and review state.')
    else:
        messages.success(request,f"Signal decision: {result['state']}. No remediation authorized.")
    return redirect('dashboard:intelligence')
