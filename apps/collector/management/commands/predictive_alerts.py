import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.collector.models import DockerBaseline


class Command(BaseCommand):
    help = 'List unexpired Docker predictions as JSON lines. Times are Unix seconds.'

    def add_arguments(self, parser):
        parser.add_argument('--container')
        parser.add_argument('--include-pending', action='store_true')

    def handle(self, *args, **options):
        if not settings.OPSHUB_PREDICTIVE_ALERTS_ENABLED:
            raise CommandError('Predictive alerts are disabled')
        rows = DockerBaseline.objects.filter(result__has_key='predictive_alerts')
        if options['container']:
            rows = rows.filter(container_name=options['container'])
        for name, result in rows.order_by('container_name').values_list(
                'container_name', 'result').iterator(chunk_size=100):
            limits = settings.OPSHUB_PREDICTIVE_LIMITS.get(name, {})
            for key, alert in result['predictive_alerts'].items():
                if (alert['expires_at'] <= timezone.now().timestamp()
                        or limits.get(key) != alert['limit']
                        or settings.OPSHUB_PREDICTIVE_SECONDS != alert['horizon_seconds']):
                    continue
                if alert['status'] == 'active' or options['include_pending']:
                    self.stdout.write(json.dumps(dict(container=name, metric=key, **alert)))
