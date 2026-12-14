from django.core.management.base import BaseCommand

from apps.dashboard.workflow import verify_due


class Command(BaseCommand):
    help = 'Assess recovery for pending reports without changing incident or plan states.'

    def handle(self, *args, **options):
        self.stdout.write(f'Checked {verify_due()} plan(s).')
