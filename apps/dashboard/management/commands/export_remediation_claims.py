"""Export bounded read-only claim evidence for offline reconciliation."""
import json

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.dashboard.models import RemediationDispatch


class Command(BaseCommand):
    help = 'Export private claim evidence while both dispatch systems are quiesced.'

    @transaction.atomic
    def handle(self, *args, **options):
        rows = list(RemediationDispatch.objects.filter(claimed_at__isnull=False)
                    .order_by('pk').values('request_id', 'resource', 'container_id', 'status')[:10001])
        if len(rows) > 10000:
            raise CommandError('Claim export exceeds bounded reconciliation limit.')
        for row in rows:
            row['request_id'] = str(row['request_id'])
        self.stdout.write(json.dumps({'version': 1, 'claims': rows}, separators=(',', ':')))
