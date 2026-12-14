from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.collector.tasks import StandaloneCollectorDaemon


class Command(BaseCommand):
    help = 'Collect Docker, Jenkins, and Prometheus telemetry until stopped. Use this process in production.'

    def handle(self, *args, **options):
        if settings.OPSHUB_COLLECTOR_BACKEND != 'local':
            raise CommandError('Celery collector mode is enabled. Start Beat and the collector worker instead.')
        self.stdout.write('Collector loop started. Stop it with Ctrl+C.')
        StandaloneCollectorDaemon.run_continuous_loop()
