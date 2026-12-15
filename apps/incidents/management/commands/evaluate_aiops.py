import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from apps.incidents.aiops_evaluation import MAX_BYTES, parse_dataset, evaluate


class Command(BaseCommand):
    help='Read-only labeled retrospective AIOps evaluation on a stable local database copy.'

    def add_arguments(self,parser):
        parser.add_argument('dataset')
        parser.add_argument('--include-dependencies',action='store_true')

    def handle(self,*args,**options):
        try:
            with Path(options['dataset']).open('rb') as source:
                cases,digest=parse_dataset(source.read(MAX_BYTES+1))
            report=evaluate(cases,include_dependencies=options['include_dependencies'])
        except (ValueError,OSError,OverflowError,RecursionError):
            raise CommandError('Invalid, unavailable or incomplete AIOps evaluation. See docs/UNIFIED_AIOPS.md.') from None
        report['dataset_sha256']=digest
        self.stdout.write(json.dumps(report,ensure_ascii=True,allow_nan=False,indent=2))
