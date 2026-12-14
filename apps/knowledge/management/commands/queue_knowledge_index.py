from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.knowledge.index_queue import enabled, prepare
from apps.knowledge.models import KnowledgeDocument


class Command(BaseCommand):
    help = 'Queue active runbooks for revision-safe background indexing.'

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument('--all', action='store_true')
        group.add_argument('--failed', action='store_true')
        group.add_argument('--document-id', type=int)

    def handle(self, *args, **options):
        if not enabled():
            raise CommandError('Enable the local Celery knowledge backend first.')
        rows = KnowledgeDocument.objects.filter(archived_at__isnull=True, collection__archived_at__isnull=True)
        if options['failed']:
            rows = rows.filter(index_status='failed')
        if options['document_id'] is not None:
            rows = rows.filter(pk=options['document_id'])
        count = 0
        for pk in rows.values_list('pk', flat=True).iterator():
            with transaction.atomic():
                doc = rows.select_for_update(of=('self',)).filter(pk=pk).first()
                if doc is None:
                    continue
                prepare(doc)
                count += 1
        self.stdout.write(f'Queued {count} document(s).')
