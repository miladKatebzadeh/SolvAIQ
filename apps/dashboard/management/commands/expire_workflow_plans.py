from django.core.management.base import BaseCommand

from apps.dashboard.workflow import expire_due


class Command(BaseCommand):
    help = 'Record expired manual remediation approval windows. No execution occurs.'

    def handle(self, *args, **options):
        self.stdout.write(f'Expired {expire_due()} plan(s).')
