"""Compare retrieval strategies using operator-labeled local document IDs."""
import json
import os
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.knowledge.evaluation import MAX_BYTES, EvaluationError, evaluate, parse_dataset
from apps.knowledge.models import KnowledgeDocument
from apps.knowledge.retrieval import retrieve_runbooks


def label_snapshot(ids):
    return dict((row[0], row[1:]) for row in KnowledgeDocument.objects.filter(
        pk__in=ids, archived_at__isnull=True, collection__archived_at__isnull=True
    ).values_list('pk', 'updated_at', 'index_revision', 'index_status'))


class Command(BaseCommand):
    help = 'Read-only labeled document retrieval benchmark (legacy vs BM25).'

    def add_arguments(self, parser):
        parser.add_argument('dataset')
        parser.add_argument('--k', type=int, default=5)
        parser.add_argument('--repeats', type=int, default=1)
        parser.add_argument('--include-vector', action='store_true')
        parser.add_argument('--expand', action='store_true', help='Compare BM25 with bilingual query expansion.')
        parser.add_argument('--rerank', action='store_true', help='Compare BM25 with local cross-encoder.')
        parser.add_argument('--indexed', action='store_true', help='Use PostgreSQL GIN candidates for BM25.')

    def handle(self, *args, **options):
        if os.getenv('OPSHUB_WORKSPACE_ID'):
            raise CommandError('Evaluation is restricted to local installations.')
        try:
            with Path(options['dataset']).open('rb') as source:
                cases, digest = parse_dataset(source.read(MAX_BYTES+1))
            ids = {pk for row in cases for pk in row['relevance']}
            # Limit IN-clause size on both supported databases.
            if len(ids) > 500:
                raise EvaluationError('Use at most 500 distinct labeled documents.')
            before = label_snapshot(ids)
            if set(before) != ids:
                raise EvaluationError('Dataset references unavailable or archived documents.')
            if options['indexed']:
                from apps.knowledge.lexical_index import index_ready
                if not index_ready():
                    raise EvaluationError('Indexed evaluation requires a valid PostgreSQL GIN index.')
            if options['rerank']:
                from apps.knowledge.reranker import model_path
                try:
                    model_path()
                except ValueError:
                    raise EvaluationError('Configure a local reranker model directory.') from None
            report = evaluate(cases, retrieve_runbooks, k=options['k'],
                repeats=options['repeats'], use_vector=options['include_vector'], indexed=options['indexed'], rerank=options['rerank'], expand=options['expand'])
            changed = before != label_snapshot(ids)
        except (OSError, EvaluationError):
            raise CommandError('Invalid evaluation input or unavailable labels. See docs/ADVANCED_RAG.md.') from None
        report.update(dataset_sha256=digest, generated_at=timezone.now().isoformat(),
            labeled_documents_changed=changed)
        self.stdout.write(json.dumps(report, indent=2, ensure_ascii=True, allow_nan=False))
        if changed or any(row['failed_cases'] for row in report['summary'].values()):
            raise CommandError('Evaluation incomplete or labels changed; report is not a valid promotion gate.')
