"""Isolated, durable vector indexing. Only document IDs and tokens enter Redis."""
import logging
import uuid
from datetime import timedelta

from celery import shared_task
from django.db.models import F, Q
from django.utils import timezone

from .chroma import get_chroma_collection, index_document, reset_chroma_cache
from .index_queue import enabled
from .models import KnowledgeCollection, KnowledgeDocument

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
RESERVATION_SECONDS = 60
SOFT_LIMIT = 150
HARD_LIMIT = 180
LEASE_SECONDS = 210


def active():
    return KnowledgeDocument.objects.filter(archived_at__isnull=True,
        collection_id__in=KnowledgeCollection.objects.filter(archived_at__isnull=True).values('pk'),
        index_revision__isnull=False)


def recover_expired(now):
    expired = active().filter(index_status='running', index_due_at__lte=now)
    failed = expired.filter(index_attempts__gte=MAX_ATTEMPTS).update(
        index_status='failed', index_token=None, index_due_at=None)
    requeued = expired.filter(index_attempts__lt=MAX_ATTEMPTS).update(
        index_status='queued', index_token=None, index_due_at=now)
    return requeued, failed


@shared_task(name='opshub.knowledge.dispatch', ignore_result=True, soft_time_limit=20, time_limit=25)
def dispatch_index():
    if not enabled():
        return
    now = timezone.now()
    recover_expired(now)
    queued = active().filter(index_status='queued', index_attempts__lt=MAX_ATTEMPTS).filter(
        Q(index_due_at__isnull=True) | Q(index_due_at__lte=now))
    for pk in list(queued.order_by('updated_at', 'pk').values_list('pk', flat=True)[:32]):
        token = uuid.uuid4()
        if not queued.filter(pk=pk).update(index_token=token,
                index_due_at=now + timedelta(seconds=RESERVATION_SECONDS)):
            continue
        try:
            index_runbook.apply_async(args=(pk, str(token)), expires=55, retry=False)
        except Exception:
            logger.warning('Index dispatch unavailable for document %s; will redispatch', pk)
            break


@shared_task(name='opshub.knowledge.index', ignore_result=True, acks_late=True,
    reject_on_worker_lost=True, soft_time_limit=SOFT_LIMIT, time_limit=HARD_LIMIT)
def index_runbook(pk, token):
    if not enabled():
        return
    try:
        token = uuid.UUID(token)
    except (ValueError, TypeError, AttributeError):
        return
    now = timezone.now()
    if not active().filter(pk=pk, index_status='queued', index_token=token,
        index_due_at__gt=now, index_attempts__lt=MAX_ATTEMPTS).update(
            index_status='running', index_attempts=F('index_attempts') + 1,
            index_due_at=now + timedelta(seconds=LEASE_SECONDS)):
        return
    owned = active().filter(pk=pk, index_status='running', index_token=token)
    try:
        document = owned.get()
    except KnowledgeDocument.DoesNotExist:
        return
    # Fence both state and actual vectors by immutable revision. A delayed task
    # may write old vectors, but it cannot overwrite the newer revision's IDs.
    owned = owned.filter(index_revision=document.index_revision)
    try:
        collection = get_chroma_collection()
        if collection is None:
            raise RuntimeError('Vector store unavailable')
        metadata = document.metadata if isinstance(document.metadata, dict) else {}
        count = index_document(collection, document.pk, document.title, document.content,
            source=metadata.get('source') or 'Manual Ingestion', metadata=metadata,
            collection_id=document.collection_id, revision=document.index_revision)
        if not count:
            raise RuntimeError('No indexable chunks')
    except Exception:
        logger.warning('Indexing failed for document %s (attempt %s)', pk, document.index_attempts)
        reset_chroma_cache()
        state = 'failed' if document.index_attempts >= MAX_ATTEMPTS else 'queued'
        due = None if state == 'failed' else timezone.now() + timedelta(seconds=30 * 2 ** (document.index_attempts - 1))
        owned.filter(index_due_at__gt=timezone.now()).update(index_status=state,
            index_token=None, index_due_at=due, index_chunks=0)
    else:
        owned.filter(index_due_at__gt=timezone.now()).update(index_status='ready',
            index_token=None, index_due_at=None, index_chunks=count)


# Autodiscovery registers the isolated PDF tasks.
from .pdf_jobs import dispatch_pdf, ingest_pdf  # noqa: E402,F401
