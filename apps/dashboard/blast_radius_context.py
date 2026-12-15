"""Permission-gated diagnostic snapshot; never changes the workflow policy."""
from django.conf import settings
from django.utils import timezone

from apps.incidents.blast_radius import analyze
from .workflow import enabled, proposer, incident_scope
from .models import DiagnosticJob


def authorized(job, actor):
    return (settings.OPSHUB_BLAST_RADIUS_ENABLED and settings.OPSHUB_RAG_GRAPH_ENABLED
        and enabled() and proposer(actor) and actor.pk==job.owner_id and job.incident_id
        and actor.has_perm('incidents.view_incident'))


def retrieve(job, actor):
    if not authorized(job,actor):
        return None
    before=incident_scope(job.incident)
    status=job.incident.status
    if status=='resolved':
        return None
    report=analyze(job.incident_id)
    actor.refresh_from_db()
    for key in ('_perm_cache','_user_perm_cache','_group_perm_cache'):
        actor.__dict__.pop(key,None)
    job.incident.refresh_from_db()
    if (not authorized(job,actor) or incident_scope(job.incident)!=before
            or job.incident.status!=status or not DiagnosticJob.objects.filter(pk=job.pk,
                owner_id=actor.pk,incident_id=job.incident_id).exists()):
        raise PermissionError('Blast radius scope or access changed.')
    return report
