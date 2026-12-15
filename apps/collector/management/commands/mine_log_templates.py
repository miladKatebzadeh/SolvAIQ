import json

from django.core.management.base import BaseCommand, CommandError
from django.db.models.functions import Right

from apps.collector.log_templates import MAX_CHARS, MAX_LINES, mine
from apps.collector.models import DockerMetric


class Command(BaseCommand):
    help = 'Compare recent Docker log templates against earlier lines of the same snapshot.'

    def add_arguments(self, parser):
        parser.add_argument('--container', required=True)
        parser.add_argument('--recent', type=int, default=5)

    def handle(self, *args, **options):
        if not 1 <= options['recent'] < MAX_LINES:
            raise CommandError('recent must be between 1 and 19')
        row = (DockerMetric.objects.filter(container_name=options['container'])
               .order_by('-id').annotate(tail=Right('container_logs', MAX_CHARS + 1))
               .values('tail', 'timestamp').first())
        if not row or not row['tail'].strip() or row['tail'].startswith('Unable to read logs ('):
            raise CommandError('No Docker log sample available')
        try:
            report = mine(row['tail'], options['recent'])
        except ImportError as exc:
            raise CommandError('Install requirements-drain3.txt in the command environment') from exc
        report['observed_at'] = row['timestamp']
        self.stdout.write(json.dumps(report, default=str))
