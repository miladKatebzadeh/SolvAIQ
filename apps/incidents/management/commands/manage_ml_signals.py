import json

from django.core.management.base import BaseCommand, CommandError
from apps.incidents.ml_signal_review import capture, list_records, review, close


class Command(BaseCommand):
    help = 'Capture, list and explicitly review local ML signals; never execute remediation.'

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest='operation',required=True)
        sub.add_parser('capture').add_argument('--resource')
        sub.add_parser('list').add_argument('--resource')
        decision = sub.add_parser('review')
        decision.add_argument('signal_id')
        choice = decision.add_mutually_exclusive_group(required=True)
        choice.add_argument('--promote',action='store_true')
        choice.add_argument('--dismiss',action='store_true')
        closure = sub.add_parser('close')
        closure.add_argument('incident_id',type=int)
        closure.add_argument('--confirm',action='store_true',required=True)

    def handle(self,*args,**options):
        try:
            op=options['operation']
            if op=='capture':
                result=capture(options['resource'])
            elif op=='list':
                result=list_records(options['resource'])
            elif op=='review':
                result=review(options['signal_id'],'promote' if options['promote'] else 'dismiss')
            else:
                result=close(options['incident_id'])
        except ValueError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(json.dumps(result,ensure_ascii=True,allow_nan=False,indent=2))
