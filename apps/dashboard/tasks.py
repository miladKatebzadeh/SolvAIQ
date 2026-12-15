"""Durable SQL-backed dispatch for read-only Celery diagnostics.

Redis messages carry only a job ID and one-time reservation token. PostgreSQL
controls eligibility, retry budget, ownership, and the final report.
"""
import logging
import os
import uuid
from datetime import timedelta

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import OperationalError
from django.db.models import F, Q
from django.utils import timezone
from requests.exceptions import RequestException

from .diagnostic_jobs import diagnose_job
from .models import DiagnosticJob

logger = logging.getLogger(__name__)
SOFT_LIMIT = 270
HARD_LIMIT = 300
LEASE_SECONDS = 330
MAX_ATTEMPTS = 3
DISPATCH_SECONDS = 60
MESSAGE_EXPIRY = 55
BATCH_SIZE = 32
FAILURE = {'summary': 'Analysis failed. Ask the administrator to check worker logs.'}
EXHAUSTED = {'summary': 'Analysis did not finish within its retry budget. Submit a new analysis if needed.'}


def enabled():
    return (settings.OPSHUB_DJANGO_UI_ENABLED and settings.OPSHUB_DIAGNOSTIC_BACKEND == 'celery'
            and not os.getenv('OPSHUB_WORKSPACE_ID'))


def _due(now):
    return Q(dispatch_after__isnull=True) | Q(dispatch_after__lte=now)


def recover_expired(now):
    # Legacy running jobs have no lease; do not guess whether they are alive.
    expired = DiagnosticJob.objects.filter(status=DiagnosticJob.Status.RUNNING,
        lease_expires_at__lte=now)
    failed = expired.filter(attempts__gte=MAX_ATTEMPTS).update(
        status=DiagnosticJob.Status.FAILED, result=EXHAUSTED, finished_at=now,
        dispatch_token=None, dispatch_after=None, lease_expires_at=None)
    recovered = expired.filter(attempts__lt=MAX_ATTEMPTS).update(
        status=DiagnosticJob.Status.QUEUED, started_at=None, dispatch_token=None,
        dispatch_after=now, lease_expires_at=None)
    if failed or recovered:
        logger.warning('Diagnostic lease recovery: requeued=%s exhausted=%s', recovered, failed)
    return recovered, failed


@shared_task(name='opshub.diagnostics.dispatch', ignore_result=True,
             soft_time_limit=20, time_limit=25)
def dispatch_diagnostics():
    if not enabled():
        return
    now = timezone.now()
    recover_expired(now)
    # The row itself is the durable outbox. Lost publications are recovered
    # when their dispatch reservation expires, including broker restarts.
    queued = DiagnosticJob.objects.filter(status=DiagnosticJob.Status.QUEUED,
        attempts__lt=MAX_ATTEMPTS).filter(_due(now))
    ids = list(queued.order_by('created_at', 'pk').values_list('pk', flat=True)[:BATCH_SIZE])
    for job_id in ids:
        token = uuid.uuid4()
        claimed = queued.filter(pk=job_id).update(
            dispatch_token=token, dispatch_after=now + timedelta(seconds=DISPATCH_SECONDS))
        if not claimed:
            continue
        try:
            run_diagnostic.apply_async(args=(job_id, str(token)), expires=MESSAGE_EXPIRY,
                retry=False)
        except Exception:
            # Do not mark a saved job failed because Redis is temporarily down.
            # Keep the cooldown to avoid hot loops during a broker outage.
            logger.warning('Diagnostic dispatch unavailable for job %s; will redispatch', job_id)
            break


def _finish(owned, *, status, result):
    return owned.update(status=status, result=result, finished_at=timezone.now(),
        dispatch_token=None, dispatch_after=None, lease_expires_at=None)


def _retry(owned, attempts):
    if attempts >= MAX_ATTEMPTS:
        return _finish(owned, status=DiagnosticJob.Status.FAILED, result=EXHAUSTED)
    return owned.update(status=DiagnosticJob.Status.QUEUED, started_at=None,
        dispatch_token=None, lease_expires_at=None,
        dispatch_after=timezone.now() + timedelta(seconds=15 * 2 ** (attempts - 1)))


@shared_task(name='opshub.diagnostics.run', ignore_result=True, acks_late=True,
             reject_on_worker_lost=True, soft_time_limit=SOFT_LIMIT, time_limit=HARD_LIMIT)
def run_diagnostic(job_id, token):
    if not enabled():
        return
    try:
        token = uuid.UUID(token)
    except (ValueError, TypeError, AttributeError):
        return
    now = timezone.now()
    claimed = DiagnosticJob.objects.filter(pk=job_id, status=DiagnosticJob.Status.QUEUED,
        dispatch_token=token, dispatch_after__gt=now, attempts__lt=MAX_ATTEMPTS).update(
        status=DiagnosticJob.Status.RUNNING, started_at=now,
        attempts=F('attempts') + 1, lease_expires_at=now + timedelta(seconds=LEASE_SECONDS))
    if not claimed:
        return
    # Fencing: an old worker must never overwrite a newer attempt's report.
    owned = DiagnosticJob.objects.filter(pk=job_id, status=DiagnosticJob.Status.RUNNING,
        dispatch_token=token, lease_expires_at__gt=timezone.now())
    attempts = MAX_ATTEMPTS
    try:
        attempts = owned.values_list('attempts', flat=True).get()
        # Initialize Laya inside the worker child, never in a prefork parent.
        from apps.mcp.diagnostics import warmup_laya
        warmup_laya()
        report = diagnose_job(job_id)
    except (SoftTimeLimitExceeded, RequestException, TimeoutError):
        logger.warning('Transient diagnostic failure for job %s', job_id)
        _retry(owned.filter(lease_expires_at__gt=timezone.now()), attempts)
    except OperationalError:
        # A database outage may prevent recording a retry. The lease sweep
        # recovers this attempt once PostgreSQL is reachable again.
        raise
    except DiagnosticJob.DoesNotExist:
        return
    except Exception:
        logger.exception('Diagnostic job %s failed', job_id)
        _finish(owned.filter(lease_expires_at__gt=timezone.now()),
                status=DiagnosticJob.Status.FAILED, result=FAILURE)
    else:
        _finish(owned.filter(lease_expires_at__gt=timezone.now()),
                status=DiagnosticJob.Status.COMPLETE, result=report)


@shared_task(name='opshub.workflow.expire', ignore_result=True, soft_time_limit=20, time_limit=25)
def expire_workflow_plans():
    from .workflow import expire_due
    return expire_due()


@shared_task(name='opshub.workflow.verify', ignore_result=True, soft_time_limit=40, time_limit=50)
def verify_workflow_recovery():
    from .workflow import verify_due
    from .recovery_escalation import sweep
    count = verify_due()
    sweep()
    return count


@shared_task(name='opshub.workflow.healing_assess', ignore_result=True, soft_time_limit=40, time_limit=50)
def assess_healing_policy():
    from .healing_policy import sweep
    return sweep()
