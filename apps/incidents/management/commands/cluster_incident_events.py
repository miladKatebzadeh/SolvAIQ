import json
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.incidents.clustering import cluster_events, MAX_EVENTS
from apps.incidents.models import Incident, IncidentEvent


class Command(BaseCommand):
    help = 'Report temporal DBSCAN clusters of recent incident signals as JSON.'

    def add_arguments(self, parser):
        parser.add_argument('--hours', type=int, default=24)
        parser.add_argument('--epsilon-seconds', type=int, default=300)
        parser.add_argument('--min-samples', type=int, default=3)
        parser.add_argument('--source', choices=Incident.Source.values)
        parser.add_argument('--resource')

    def handle(self, *args, **options):
        hours = options['hours']
        epsilon = options['epsilon_seconds']
        minimum = options['min_samples']
        if not 1 <= hours <= 168:
            raise CommandError('hours must be between 1 and 168')
        if not 1 <= epsilon <= 3600 or not 2 <= minimum <= MAX_EVENTS:
            raise CommandError(f'epsilon-seconds must be 1..3600 and min-samples 2..{MAX_EVENTS}')
        end = timezone.now()
        start = end - timedelta(hours=hours)
        types = IncidentEvent.EventType
        query = IncidentEvent.objects.filter(
            created_at__range=(start, end),
            event_type__in=(types.CREATED, types.OCCURRENCE, types.REOPENED))
        for field in ('source', 'resource'):
            if options[field] is not None:
                query = query.filter(**{'incident__' + field: options[field]})
        rows = list(query.order_by('-created_at', '-id').values(
            'id', 'incident_id', 'created_at', 'incident__source', 'incident__resource'
        )[:MAX_EVENTS + 1])
        report = cluster_events(rows[:MAX_EVENTS], epsilon, minimum)
        report.update(window_start=start.isoformat(), window_end=end.isoformat(),
                      truncated=len(rows) > MAX_EVENTS)
        self.stdout.write(json.dumps(report))
