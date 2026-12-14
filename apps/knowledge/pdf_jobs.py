"""Persist PDF bytes in SQL, extract in a bounded worker, then commit ingestion."""
import io
import logging
import os
import uuid
from datetime import timedelta

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F, Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .document_service import MAX_UPLOAD_BYTES, ingest_document
from .models import PDFIngestionJob

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
MAX_PAGES = 500


def enabled():
    return settings.OPSHUB_PDF_ASYNC and settings.OPSHUB_KNOWLEDGE_BACKEND == 'celery' and not os.getenv('OPSHUB_WORKSPACE_ID')


def authorized(user):
    return user.is_active and user.is_staff and user.has_perms([
        'knowledge.add_knowledgedocument', 'knowledge.change_knowledgedocument'])


def enqueue(owner, upload, *, collection=None, title='', source=''):
    if not enabled() or not authorized(owner):
        raise ValidationError({'file': 'Background PDF ingestion is unavailable.'})
    if not upload.name.lower().endswith('.pdf') or not 0 < upload.size <= MAX_UPLOAD_BYTES:
        raise ValidationError({'file': 'Select a PDF no larger than 25 MB.'})
    if collection is not None and collection.archived_at is not None:
        raise ValidationError({'collection': 'Collection is not available.'})
    raw = upload.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES or not raw.startswith(b'%PDF-'):
        raise ValidationError({'file': 'Invalid PDF header or file size.'})
    try:
        with transaction.atomic():
            return PDFIngestionJob.objects.create(owner=owner, collection=collection,
                filename=os.path.basename(upload.name)[:240], title=title, source=source,
                payload=raw, due_at=timezone.now())
    except IntegrityError:
        if PDFIngestionJob.objects.filter(owner=owner, status__in=['queued', 'running']).exists():
            raise ValidationError({'file': 'You already have a PDF ingestion in progress.'})
        raise


def extract_pdf(raw):
    import pypdf
    reader = pypdf.PdfReader(io.BytesIO(raw))
    if reader.is_encrypted:
        raise ValueError('Encrypted PDF')
    if len(reader.pages) > MAX_PAGES:
        raise ValueError('Page limit')
    pieces, size = [], 0
    for page in reader.pages:
        text = page.extract_text() or ''
        size += len(text.encode('utf-8')) + 1
        if size > MAX_UPLOAD_BYTES:
            raise ValueError('Extracted text too large')
        pieces.append(text)
    return '\n'.join(pieces)


def recover(now):
    expired = PDFIngestionJob.objects.filter(status='running', due_at__lte=now)
    expired.filter(attempts__gte=MAX_ATTEMPTS).update(status='failed', payload=None, token=None,
        due_at=None, finished_at=now, error='PDF processing exceeded its retry budget.')
    expired.filter(attempts__lt=MAX_ATTEMPTS).update(status='queued', token=None, due_at=now)


@shared_task(name='opshub.pdf.dispatch', ignore_result=True, soft_time_limit=20, time_limit=25)
def dispatch_pdf():
    if not enabled():
        return
    now = timezone.now()
    recover(now)
    due = PDFIngestionJob.objects.filter(status='queued', attempts__lt=MAX_ATTEMPTS).filter(
        Q(due_at__isnull=True) | Q(due_at__lte=now))
    for pk in list(due.order_by('created_at', 'pk').values_list('pk', flat=True)[:16]):
        token = uuid.uuid4()
        if not due.filter(pk=pk).update(token=token, due_at=now + timedelta(seconds=60)):
            continue
        try:
            ingest_pdf.apply_async(args=(pk, str(token)), expires=55, retry=False)
        except Exception:
            logger.warning('PDF dispatch unavailable for job %s', pk)
            break


def _failed(owned, message):
    owned.filter(due_at__gt=timezone.now()).update(status='failed', payload=None, token=None,
        due_at=None, error=message, finished_at=timezone.now())


@shared_task(name='opshub.pdf.ingest', ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=150, time_limit=180)
def ingest_pdf(pk, token):
    if not enabled():
        return
    try:
        token = uuid.UUID(token)
    except (TypeError, ValueError, AttributeError):
        return
    now = timezone.now()
    if not PDFIngestionJob.objects.filter(pk=pk, status='queued', token=token,
        due_at__gt=now, attempts__lt=MAX_ATTEMPTS).update(status='running',
            attempts=F('attempts') + 1, due_at=now + timedelta(seconds=210)):
        return
    owned = PDFIngestionJob.objects.filter(pk=pk, status='running', token=token)
    try:
        job = owned.select_related('owner').get()
    except PDFIngestionJob.DoesNotExist:
        return
    try:
        if not authorized(job.owner):
            raise PermissionError
        text = extract_pdf(bytes(job.payload or b''))
        # Ingestion and job completion commit together. A stale worker may
        # extract text but cannot ingest it after losing its reservation.
        with transaction.atomic():
            locked = owned.select_for_update().filter(due_at__gt=timezone.now()).first()
            if locked is None:
                return
            if not authorized(locked.owner):
                raise PermissionError
            document, _, _ = ingest_document({'title': locked.title or locked.filename,
                'source': locked.source, 'content': text}, actor=locked.owner.get_username(),
                collection_id=locked.collection_id)
            locked.status = 'complete'
            locked.document = document
            locked.payload = None
            locked.token = None
            locked.due_at = None
            locked.finished_at = timezone.now()
            locked.save(update_fields=['status', 'document', 'payload', 'token', 'due_at', 'finished_at'])
    except OperationalError:
        raise  # Lease recovery handles DB outages.
    except SoftTimeLimitExceeded:
        if job.attempts >= MAX_ATTEMPTS:
            _failed(owned, 'PDF processing exceeded its retry budget.')
        else:
            owned.filter(due_at__gt=timezone.now()).update(status='queued', token=None,
                due_at=timezone.now() + timedelta(seconds=30 * job.attempts))
    except PermissionError:
        _failed(owned, 'Operator permission revoked.')
    except Exception:
        logger.warning('PDF ingestion failed for job %s', pk)
        _failed(owned, 'Could not process this PDF. Check file format, page limit and extracted text.')
