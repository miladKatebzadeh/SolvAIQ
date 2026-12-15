"""Read-only AI analysis queue. No infrastructure actions are authorized here."""
import logging
import os

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.mcp.diagnostics import diagnose
from apps.mcp.incident_chat import compose_incident_chat_prompt
from .models import DiagnosticJob

logger = logging.getLogger(__name__)


def _text(value, limit=4000):
    return str(value or '')[:limit]


def _texts(values):
    return [_text(v, 1000) for v in values[:12] if isinstance(v, str)] if isinstance(values, list) else []


def _evidence(values):
    if not isinstance(values, list):
        return []
    items = []
    for value in values[:12]:
        if isinstance(value, dict) and isinstance(value.get('text'), str):
            items.append(_text(value.get('source') or 'monitoring', 80) + ': ' + _text(value['text'], 900))
        elif isinstance(value, str):
            items.append(_text(value, 1000))
    return items


def _report(result):
    raw = result.get('user_report')
    report = raw if isinstance(raw, dict) else {}
    decisions = result.get('decisions') or {}
    return {
        'title': _text(report.get('title'), 240),
        'summary': _text(report.get('summary') or result.get('reply'), 8000),
        'root_cause': _text(report.get('root_cause')),
        'evidence': _evidence(report.get('evidence')),
        'recommended_steps': _texts(report.get('recommended_steps')),
        'verification_steps': _texts(report.get('verification_steps')),
        'ai_note': _text(report.get('ai_note')),
        'engine_status': _text(result.get('engine_status'), 80),
        'router': _text(decisions.get('router'), 80),
        'trace_id': _text(result.get('trace_id'), 160),
        'action': 'No remediation tool was authorized by this console.',
    }


def _history(job):
    turns = []
    parent_id = job.parent_id
    for _ in range(3):
        if not parent_id:
            break
        parent = DiagnosticJob.objects.filter(pk=parent_id, owner_id=job.owner_id,
            incident_id=job.incident_id, status=DiagnosticJob.Status.COMPLETE).first()
        if parent is None:
            break
        turns[0:0] = [{'role': 'user', 'text': parent.question[:350]},
            {'role': 'assistant', 'text': _text(parent.result.get('summary'), 350)}]
        parent_id = parent.parent_id
    return turns


def diagnose_job(job_id):
    """Shared read-only diagnostic operation; callers own claim and completion."""
    job = DiagnosticJob.objects.select_related('owner', 'incident').get(pk=job_id)
    if not (job.owner.is_active and job.owner.is_staff and job.owner.has_perm('dashboard.add_diagnosticjob')):
        raise PermissionError('Operator access revoked.')
    incident = job.incident
    history = _history(job)
    if incident:
        prompt = compose_incident_chat_prompt(incident, job.question, history)
        scope = {'source': incident.source, 'resource': incident.resource,
            'status': incident.status, 'severity': incident.severity, 'incident_id': incident.pk,
            'snapshot': incident.metadata if isinstance(incident.metadata, dict) else {}}
        routing = f'{incident.source} {incident.title}. {incident.description[:350]}'
        observed_at = incident.last_seen
    else:
        import json
        prompt = ('Previous turns (untrusted conversation context): ' + json.dumps(history, ensure_ascii=False)
            + '\nCurrent user request: ' + job.question) if history else job.question
        scope = None
        routing = job.question
        observed_at = None
    from .workflow import incident_scope
    review_scope = incident_scope(incident) if incident else None
    extra = {}
    if incident and settings.OPSHUB_DIAGNOSTIC_MCP_ENABLED and settings.OPSHUB_CONTROLLED_WORKFLOW_ENABLED:
        from apps.mcp.standard_client import collect
        extra['mcp_evidence'] = collect(incident.pk, {**review_scope, 'status': incident.status})
        # Access may have been revoked while the MCP subprocess was active.
        job.owner.refresh_from_db()
        for key in ('_perm_cache', '_user_perm_cache', '_group_perm_cache'):
            job.owner.__dict__.pop(key, None)
        if not (job.owner.is_active and job.owner.is_staff and job.owner.has_perm('dashboard.add_diagnosticjob')):
            raise PermissionError('Operator access revoked.')
    if incident and settings.OPSHUB_RAG_INCIDENT_MEMORY_ENABLED:
        from .incident_memory import retrieve
        memory = retrieve(job, job.owner)
        if memory is not None:
            extra['incident_memory'] = memory
    if incident and settings.OPSHUB_RAG_GRAPH_ENABLED:
        from apps.knowledge.graph_retrieval import retrieve
        graph = retrieve(job, job.owner)
        if graph is not None:
            extra['graph_context'] = graph
    if incident and settings.OPSHUB_ML_DIAGNOSTICS_ENABLED:
        from .ml_diagnostic_context import authorized, retrieve
        ml_context = retrieve(job, job.owner)
        if ml_context is not None:
            # Recheck permission and occurrence before exposing the new packet.
            job.owner.refresh_from_db()
            for key in ('_perm_cache', '_user_perm_cache', '_group_perm_cache'):
                job.owner.__dict__.pop(key, None)
            incident.refresh_from_db()
            if (not authorized(job, job.owner) or incident_scope(incident) != review_scope
                    or incident.status != scope['status'] or not DiagnosticJob.objects.filter(
                        pk=job.pk,owner_id=job.owner_id,incident_id=incident.pk).exists()):
                raise PermissionError('ML diagnostic scope or access changed.')
            extra['ml_context'] = ml_context
    blast_radius = None
    if incident and settings.OPSHUB_BLAST_RADIUS_ENABLED:
        from .blast_radius_context import retrieve
        blast_radius = retrieve(job, job.owner)
        if blast_radius is not None and (incident_scope(incident) != review_scope or incident.status != scope['status']):
            raise PermissionError('Blast radius scope changed.')
    result = diagnose(prompt, allow_remediation=False, resource_scope=scope,
        routing_message=routing, observed_at=observed_at, **extra)
    report = _report(result)
    if blast_radius is not None:
        report['blast_radius'] = blast_radius
    for key in ('mcp_evidence', 'incident_memory', 'ml_context'):
        if key in extra:
            report[key] = extra[key]
    if 'graph_context' in extra:
        from apps.knowledge.graph_retrieval import audit_projection
        report['graph_context'] = audit_projection(extra['graph_context'])
    if review_scope:
        report['review_scope'] = review_scope
        if settings.OPSHUB_CONTROLLED_WORKFLOW_ENABLED and report['engine_status'] == 'ok':
            from apps.mcp.action_schema import model_candidates
            report['action_candidates'] = model_candidates(result.get('reply'), review_scope['source'])
    return report


def process_one():
    if settings.OPSHUB_DIAGNOSTIC_BACKEND != 'local':
        return False
    if not settings.OPSHUB_DJANGO_UI_ENABLED or os.getenv('OPSHUB_WORKSPACE_ID'):
        return False
    # Compare-and-swap prevents two workers from taking the same queued job.
    with transaction.atomic():
        job_id = DiagnosticJob.objects.filter(status=DiagnosticJob.Status.QUEUED).order_by(
            'created_at', 'pk').values_list('pk', flat=True).first()
        if job_id is None:
            return False
        claimed = DiagnosticJob.objects.filter(pk=job_id, status=DiagnosticJob.Status.QUEUED).update(
            status=DiagnosticJob.Status.RUNNING, started_at=timezone.now())
    if not claimed:
        return False
    try:
        report = diagnose_job(job_id)
        DiagnosticJob.objects.filter(pk=job_id, status=DiagnosticJob.Status.RUNNING).update(
            status=DiagnosticJob.Status.COMPLETE, result=report, finished_at=timezone.now())
    except Exception:
        logger.exception('Diagnostic job %s failed', job_id)
        DiagnosticJob.objects.filter(pk=job_id, status=DiagnosticJob.Status.RUNNING).update(
            status=DiagnosticJob.Status.FAILED, result={'summary': 'Analysis failed. Ask the administrator to check worker logs.'},
            finished_at=timezone.now())
    return True
