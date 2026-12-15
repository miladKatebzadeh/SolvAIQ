import json

from django.core.management.base import BaseCommand, CommandError

from apps.incidents.topology import correlate


class Command(BaseCommand):
    help = 'Find preceding signals on declared dependencies of a single incident event.'

    def add_arguments(self, parser):
        parser.add_argument('--event-id', required=True, type=int)
        parser.add_argument('--seconds', type=int, default=300)

    def handle(self, *args, **options):
        try:
            report = correlate(options['event_id'], options['seconds'])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(report))
