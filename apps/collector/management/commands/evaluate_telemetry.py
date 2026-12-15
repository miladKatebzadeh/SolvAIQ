import json
import sys

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.collector.ml_evaluation import evaluate
from apps.collector.models import DockerBaseline

MAX_INPUT = 262144


class Command(BaseCommand):
    help = 'Evaluate a single stored Docker baseline or replay an ordered JSON array from stdin.'

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument('--container')
        mode.add_argument('--stdin-json', action='store_true')

    def handle(self, *args, **options):
        observed_at = None
        try:
            if options['stdin_json']:
                raw = sys.stdin.read(MAX_INPUT + 1)
                if len(raw) > MAX_INPUT:
                    raise CommandError('Input exceeds 262144 characters')
                rows = json.loads(raw)
            else:
                if not settings.OPSHUB_STATISTICAL_ANOMALY_ENABLED:
                    raise CommandError('Statistical collection is disabled')
                row = DockerBaseline.objects.filter(container_name=options['container']).values(
                    'history', 'observed_at').first()
                if not row:
                    raise CommandError('No baseline for this container')
                rows = row['history']
                observed_at = row['observed_at'].isoformat()
            report = evaluate(rows)
        except (ValueError, RecursionError, OverflowError) as exc:
            raise CommandError('Invalid telemetry. Check JSON, sample count, timestamps and labels.') from exc
        report['observed_at'] = observed_at
        self.stdout.write(json.dumps(report, allow_nan=False))
