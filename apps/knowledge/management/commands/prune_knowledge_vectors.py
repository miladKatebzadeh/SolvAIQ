"""Conservative offline maintenance; preview by default."""
import os
import uuid

from django.core.management.base import BaseCommand, CommandError

from apps.knowledge.chroma import get_chroma_collection
from apps.knowledge.models import KnowledgeDocument, PDFIngestionJob


def stale_ids(batch):
    candidates = []
    for vector_id, metadata in zip(batch.get('ids', []), batch.get('metadatas', [])):
        if not isinstance(metadata, dict):
            continue
        try:
            pk = int(metadata['document_id'])
            if pk <= 0:
                continue
            revision = metadata.get('index_revision')
            if revision:
                revision = str(uuid.UUID(revision))
                # Never delete arbitrary or malformed IDs.
                prefix = f'{pk}:{revision}:'
                if not vector_id.startswith(prefix) or not vector_id[len(prefix):].isdigit():
                    continue
            elif not vector_id.startswith(f'{pk}:') or not vector_id[len(f'{pk}:'):].isdigit():
                continue
        except (TypeError, ValueError, KeyError, AttributeError):
            continue
        candidates.append((vector_id, pk, revision))
    rows = {row[0]: row[1:] for row in KnowledgeDocument.objects.filter(
        pk__in={pk for _, pk, _ in candidates}).values_list(
            'pk', 'index_revision', 'archived_at', 'collection__archived_at')}
    for vector_id, pk, revision in candidates:
        row = rows.get(pk)
        if row is None:
            yield vector_id
            continue
        current, archived, collection_archived = row
        # Collection archival can be reversed by legacy clients: retain its vectors.
        if archived is not None or (current is not None and str(current) != revision):
            yield vector_id


class Command(BaseCommand):
    help = 'Preview or explicitly prune stale vector IDs during offline maintenance.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--confirm-offline', action='store_true')
        parser.add_argument('--limit', type=int, default=1000)

    def handle(self, *args, **options):
        if os.getenv('OPSHUB_WORKSPACE_ID'):
            raise CommandError('This command is restricted to local installations.')
        limit = options['limit']
        if not 1 <= limit <= 10000:
            raise CommandError('Limit must be between 1 and 10000.')
        if options['apply']:
            if not options['confirm_offline']:
                raise CommandError('Stop all web writers, Beat and workers; then use --confirm-offline.')
            if KnowledgeDocument.objects.filter(index_status='running').exists() or PDFIngestionJob.objects.filter(status='running').exists():
                raise CommandError('Running index or PDF jobs exist; resolve them before cleanup.')
        collection = get_chroma_collection()
        if collection is None:
            raise CommandError('ChromaDB unavailable.')
        found = []
        offset = 0
        # Complete enumeration before deleting; otherwise offset paging can skip IDs.
        while offset < limit:
            size = min(200, limit - offset)
            batch = collection.get(limit=size, offset=offset, include=['metadatas'])
            count = len(batch.get('ids') or [])
            if not count:
                break
            found.extend(stale_ids(batch))
            offset += count
            if count < size:
                break
        if options['apply']:
            for start in range(0, len(found), 200):
                collection.delete(ids=found[start:start + 200])
        self.stdout.write(f'Inspected {offset} vectors; {"deleted" if options["apply"] else "would delete"} {len(found)}.')
        if offset >= limit:
            self.stdout.write('Scan limit reached; the result is not a whole-collection assessment.')
