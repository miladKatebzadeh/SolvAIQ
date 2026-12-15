import json

from django.core.management.base import BaseCommand, CommandError
from apps.incidents.blast_radius import analyze


class Command(BaseCommand):
    help='Read-only declared downstream exposure for an active incident.'

    def add_arguments(self,parser):
        parser.add_argument('--incident-id',type=int,required=True)

    def handle(self,*args,**options):
        try:
            report=analyze(options['incident_id'])
        except ValueError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(json.dumps(report,ensure_ascii=True,allow_nan=False,indent=2))
