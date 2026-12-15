import json
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.collector.forecast import forecast
from apps.collector.models import DockerBaseline


class Command(BaseCommand):
    help = 'Forecast CPU percent and memory MiB from one Docker baseline.'

    def add_arguments(self, parser):
        parser.add_argument('--container', required=True)
        parser.add_argument('--seconds', type=int, default=60)
        parser.add_argument('--cpu-limit', type=float)
        parser.add_argument('--memory-limit-mib', type=float)

    def handle(self, *args, **options):
        if not (settings.OPSHUB_STATISTICAL_ANOMALY_ENABLED and settings.OPSHUB_FORECAST_ENABLED):
            raise CommandError('Enable statistical collection and forecasting first')
        row = DockerBaseline.objects.filter(container_name=options['container']).values(
            'history', 'observed_at').first()
        if not row:
            raise CommandError('No baseline for this container')
        at = row['observed_at']
        limits = dict(cpu_percent=options['cpu_limit'], mem_usage_mb=options['memory_limit_mib'])
        try:
            result = forecast(row['history'], at.timestamp(), timezone.now().timestamp(),
                              options['seconds'], limits)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        result['observed_at'] = at.isoformat()
        if result['status'] == 'ready':
            result['target_at'] = (at + timedelta(seconds=options['seconds'])).isoformat()
        self.stdout.write(json.dumps(result, allow_nan=False))
