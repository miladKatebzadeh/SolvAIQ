"""Shared runbook document operations; SQL is authoritative, vector indexing is best effort."""
import io
import logging
import uuid

from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify
from rest_framework.exceptions import ValidationError

from apps.audit.models import AuditEvent
from .chroma import delete_document_vectors, get_chroma_collection, index_document
from .ingestion import content_fingerprint, parse_front_matter
from .models import KnowledgeCollection, KnowledgeDocument
from .index_queue import enabled as async_index_enabled, prepare as prepare_index

logger = logging.getLogger(__name__)
MAX_UPLOAD_BYTES = 25 * 1024 * 1024

try:
    import pypdf
except ImportError:
    pypdf = None


def extract_text_from_pdf(raw):
    if pypdf is None:
        raise ValidationError({'file': 'PDF support is not installed.'})
    reader = pypdf.PdfReader(io.BytesIO(raw))
    return '\n'.join(text for page in reader.pages if (text := page.extract_text()))


def clean_text(value):
    if not isinstance(value, str):
        raise ValidationError({'detail': 'Text fields must be strings.'})
    return value.replace('\x00', '').strip()


def _front_matter(content):
    try:
        return parse_front_matter(content)[0]
    except ValueError as exc:
        raise ValidationError({'content': str(exc)}) from exc


def _index(document, source=None):
    if async_index_enabled() or document.archived_at is not None:
        return 0  # Durable queue state was committed with the document.
    count = 0
    try:
        collection = get_chroma_collection()
        if collection is not None and document.content:
            metadata = document.metadata if isinstance(document.metadata, dict) else {}
            extra = {'revision': document.index_revision} if document.index_revision else {}
            count = index_document(collection, document.pk, document.title, document.content,
                source or metadata.get('source') or 'Manual Ingestion',
                metadata=metadata, collection_id=document.collection_id, **extra)
    except Exception:
        logger.exception('Chroma index failed for document %s', document.pk)
    if document.index_revision:
        state = 'ready' if count else 'failed'
        KnowledgeDocument.objects.filter(pk=document.pk, index_revision=document.index_revision,
            archived_at__isnull=True).update(index_status=state, index_chunks=count,
                index_due_at=None, index_token=None)
        document.index_status, document.index_chunks = state, count
    return count


def ingest_document(data, uploaded_file=None, *, actor='system', collection_id=None):
    file_content = ''
    file_name = ''
    if uploaded_file is not None:
        if uploaded_file.size > MAX_UPLOAD_BYTES:
            raise ValidationError({'file': 'File exceeds 25 MB.'})
        file_name = uploaded_file.name
        raw = uploaded_file.read()
        if file_name.lower().endswith('.pdf'):
            try:
                file_content = extract_text_from_pdf(raw)
            except ValidationError:
                raise
            except Exception as exc:
                logger.exception('PDF parse failed')
                raise ValidationError({'file': 'Could not read that PDF.'}) from exc
        else:
            file_content = raw.decode('utf-8', errors='ignore')
    content = clean_text(data.get('content') or file_content)
    if not content:
        raise ValidationError({'detail': 'Unable to extract any valid text content.'})
    if len(content.encode('utf-8')) > MAX_UPLOAD_BYTES:
        raise ValidationError({'content': 'Text exceeds 25 MB.'})
    front_matter = _front_matter(content)
    title = clean_text(data.get('title') or front_matter.get('title') or file_name or 'Untitled Runbook')
    source = clean_text(data.get('source') or 'Manual Ingestion') or 'Manual Ingestion'
    if not title or len(title) > 240:
        raise ValidationError({'title': 'Title must contain 1–240 characters.'})
    metadata = {**front_matter, 'title': title, 'source': source, 'content_hash': content_fingerprint(content)}
    runbook_id = str(front_matter.get('id') or '').strip()
    runbook_slug = slugify(runbook_id) if runbook_id else ''
    if runbook_id and not runbook_slug:
        runbook_slug = content_fingerprint(runbook_id)[:32]
    external_id = f'runbook_{runbook_slug[:160]}' if runbook_slug else f'ext_{uuid.uuid4().hex[:12]}'

    with transaction.atomic():
        active = KnowledgeCollection.objects.filter(archived_at__isnull=True)
        if collection_id is not None:
            collection = active.filter(pk=collection_id).first()
            if collection is None:
                raise ValidationError({'collection': 'Collection is no longer available.'})
        else:
            collection = active.first()
            if collection is None:
                collection, _ = KnowledgeCollection.objects.get_or_create(
                    name='global-ops-knowledge-base',
                    defaults={'description': 'Global Ops Knowledge Base', 'provider': 'chromadb'})
                if collection.archived_at is not None:
                    raise ValidationError({'collection': 'Create an active collection before ingesting documents.'})
        collection = KnowledgeCollection.objects.select_for_update().get(pk=collection.pk)
        if collection.archived_at is not None:
            raise ValidationError({'collection': 'Collection is no longer available.'})
        active_docs = KnowledgeDocument.objects.select_for_update().filter(collection=collection, archived_at__isnull=True)
        document = active_docs.filter(external_id=external_id).first()
        if document is None and runbook_id:
            document = active_docs.filter(metadata__id=runbook_id).first()
        if document is None:
            document = active_docs.filter(metadata__content_hash=metadata['content_hash']).first()
        updated = document is not None
        if updated:
            document.title, document.content, document.metadata = title, content, metadata
            document.save(update_fields=['title', 'content', 'metadata', 'updated_at'])
        else:
            if KnowledgeDocument.objects.filter(collection=collection, external_id=external_id).exists():
                raise ValidationError({'detail': 'A matching archived runbook already exists. Use a new runbook ID.'})
            document = KnowledgeDocument.objects.create(collection=collection, external_id=external_id,
                title=title, content=content, metadata=metadata)
        prepare_index(document)
        AuditEvent.objects.create(actor=actor, action='update' if updated else 'create',
            resource_type='document', resource_id=str(document.pk),
            payload={'title': title, **({'reason': 'idempotent knowledge ingestion'} if updated else {})})
    return document, updated, _index(document, source)


def update_document(serializer, *, actor='system', source=None):
    with transaction.atomic():
        serializer.instance = KnowledgeDocument.objects.select_for_update().get(pk=serializer.instance.pk)
        if serializer.instance.archived_at is not None:
            raise ValidationError({'detail': 'Archived documents cannot be edited.'})
        content = serializer.validated_data.get('content', serializer.instance.content)
        if not content or len(content.encode('utf-8')) > MAX_UPLOAD_BYTES:
            raise ValidationError({'content': 'Provide nonempty text no larger than 25 MB.'})
        front_matter = _front_matter(content)
        document = serializer.save()
        metadata = document.metadata if isinstance(document.metadata, dict) else {}
        source = source or metadata.get('source') or 'Manual Ingestion'
        runbook_fields = {'id', 'section', 'component', 'title', 'keywords'}
        document.metadata = {**{k: v for k, v in metadata.items() if k not in runbook_fields},
            **front_matter, 'title': document.title, 'source': source,
            'content_hash': content_fingerprint(document.content)}
        document.save(update_fields=['metadata', 'updated_at'])
        prepare_index(document, archived=document.archived_at is not None)
        AuditEvent.objects.create(actor=actor, action='update', resource_type='document',
            resource_id=str(document.pk), payload={'title': document.title})
    return document, _index(document, source)


def archive_document(document, *, actor='system'):
    with transaction.atomic():
        document = KnowledgeDocument.objects.select_for_update().get(pk=document.pk)
        if document.archived_at is not None:
            return
        document.archived_at = timezone.now()
        document.save(update_fields=['archived_at', 'updated_at'])
        prepare_index(document, archived=True)
        AuditEvent.objects.create(actor=actor, action='delete', resource_type='document',
            resource_id=str(document.pk), payload={'mode': 'soft_delete'})
    if document.index_revision is not None:
        # Old revisions are not returned by retrieval; purge during maintenance.
        return
    try:
        collection = get_chroma_collection()
        if collection is not None:
            delete_document_vectors(collection, document.pk)
    except Exception:
        logger.exception('Chroma delete failed for document %s', document.pk)
