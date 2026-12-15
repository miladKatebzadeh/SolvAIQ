import json

from django.core.management.base import BaseCommand, CommandError
from apps.incidents.models import Incident
from apps.incidents.signals import preview


class Command(BaseCommand):
    help = 'Read-only local preview of versioned monitoring and ML signals.'

    def add_arguments(self, parser):
        parser.add_argument('--source',choices=Incident.Source.values)
        parser.add_argument('--resource')
        parser.add_argument('--hours',type=int,default=24)

    def handle(self,*args,**options):
        try:
            result=preview(source=options['source'],resource=options['resource'],hours=options['hours'])
        except ValueError:
            raise CommandError('Invalid local signal preview scope or data.') from None
        self.stdout.write(json.dumps(result,ensure_ascii=True,allow_nan=False,indent=2))
