import json

from django.core.management.base import BaseCommand, CommandError
from apps.incidents.models import Incident
from apps.incidents.prioritization import prioritize


class Command(BaseCommand):
    help='Preview explainable incident priority without changing severity or state.'

    def add_arguments(self,parser):
        parser.add_argument('--source',choices=Incident.Source.values)
        parser.add_argument('--resource')
        parser.add_argument('--include-dependencies',action='store_true')

    def handle(self,*args,**options):
        try:
            report=prioritize(source=options['source'],resource=options['resource'],
                include_dependencies=options['include_dependencies'])
        except ValueError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(json.dumps(report,ensure_ascii=True,allow_nan=False,indent=2))
