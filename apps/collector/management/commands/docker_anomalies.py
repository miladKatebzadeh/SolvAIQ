import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.collector.models import DockerBaseline


class Command(BaseCommand):
    help = 'Display the last statistical Docker observations as JSON lines.'

    def add_arguments(self, parser):
        parser.add_argument('--container')
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument('--forest', action='store_true', help='Only Isolation Forest anomalies')
        mode.add_argument('--all', action='store_true', help='Include normal and warming rows')

    def handle(self, *args, **options):
        if not settings.OPSHUB_STATISTICAL_ANOMALY_ENABLED:
            raise CommandError('Statistical analysis is disabled')
        rows = DockerBaseline.objects.order_by('-observed_at', 'container_name')
        if options['container']:
            rows = rows.filter(container_name=options['container'])
        if options['forest']:
            if not getattr(settings, 'OPSHUB_ISOLATION_FOREST_ENABLED', False):
                raise CommandError('Isolation Forest is disabled')
            rows = rows.filter(result__isolation_forest__status='anomaly')
        elif not options['all']:
            rows = rows.filter(result__status='anomaly')
        for row in rows.values('container_name', 'observed_at', 'result')[:100]:
            self.stdout.write(json.dumps(row, default=str, allow_nan=False))
