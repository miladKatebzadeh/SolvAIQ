"""One-time offline re-encryption before rotating the old Django signing key."""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.mcp.models import SystemSetting
from apps.mcp.secrets import FERNET_PREFIX, PREFIX, credential_cipher, decrypt_secret, encrypt_secret


class Command(BaseCommand):
    help = 'Inspect stored credentials. With --apply, re-encrypt legacy rows atomically.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    @transaction.atomic
    def handle(self, *args, **options):
        try:
            cipher = credential_cipher()
        except Exception:
            raise CommandError('Invalid credential key.') from None
        if not cipher:
            raise CommandError('Dedicated credential key required.')
        pending = 0
        rows = SystemSetting.objects.select_for_update().filter(
            key__in=['jenkins_token', 'langfuse_secret_key']).exclude(value='').order_by('pk')
        for row in rows:
            if row.value.startswith('enc:') and not row.value.startswith((PREFIX, FERNET_PREFIX)):
                raise CommandError('Unknown credential format. No changes committed.')
            plain = decrypt_secret(row.value)
            if not plain:
                raise CommandError('Credential verification failed. No changes committed.')
            if row.value.startswith(FERNET_PREFIX):
                continue
            pending += 1
            if options['apply']:
                row.value = encrypt_secret(plain)
                if decrypt_secret(row.value) != plain:
                    raise CommandError('Re-encryption failed.')
                row.save(update_fields=['value'])
        label = 'Re-encrypted' if options['apply'] else 'Pending'
        self.stdout.write(f'{label} credentials: {pending}')
