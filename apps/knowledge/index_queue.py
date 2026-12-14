"""Durable revision state, committed in the same SQL transaction as content."""
import os
import uuid

from django.conf import settings
from django.utils import timezone


def enabled():
    return settings.OPSHUB_KNOWLEDGE_BACKEND == 'celery' and not os.getenv('OPSHUB_WORKSPACE_ID')


def prepare(document, *, archived=False):
    # Keep revision fencing even if a previously queued installation rolls back.
    if not enabled() and document.index_revision is None:
        return
    document.index_revision = uuid.uuid4()
    document.index_status = 'archived' if archived else 'queued'
    document.index_attempts = 0
    document.index_due_at = None if archived else timezone.now()
    document.index_token = None
    document.index_chunks = 0
    document.save(update_fields=['index_revision', 'index_status', 'index_attempts',
        'index_due_at', 'index_token', 'index_chunks'])
