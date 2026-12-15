import json

from django.core.management.base import BaseCommand, CommandError
from apps.incidents.signal_correlation import correlate


class Command(BaseCommand):
    help = 'Read-only temporal association of recorded incident events and captured ML signals.'

    def add_arguments(self, parser):
        anchors = parser.add_mutually_exclusive_group(required=True)
        anchors.add_argument('--event-id',type=int)
        anchors.add_argument('--signal-id')
        parser.add_argument('--seconds',type=int,default=300)
        parser.add_argument('--include-dependencies',action='store_true')

    def handle(self,*args,**options):
        try:
            result = correlate(event_id=options['event_id'],signal_id=options['signal_id'],
                seconds=options['seconds'],include_dependencies=options['include_dependencies'])
        except ValueError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(json.dumps(result,ensure_ascii=True,allow_nan=False,indent=2))
