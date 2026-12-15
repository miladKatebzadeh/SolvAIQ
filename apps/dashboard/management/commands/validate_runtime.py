"""Fail early on missing or example credentials in the Compose runtime."""
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.mcp.secrets import credential_cipher


class Command(BaseCommand):
    help = 'Validate required private deployment credentials without displaying them.'

    def handle(self, *args, **options):
        errors = []
        for key, minimum in [('DJANGO_SECRET_KEY', 32), ('DB_PASSWORD', 16), ('OPSHUB_API_KEY', 32)]:
            value = os.getenv(key, '')
            if len(value) < minimum or value.startswith('REPLACE_'):
                errors.append(key)
        try:
            if credential_cipher() is None:
                errors.append('OPSHUB_CREDENTIAL_KEY')
        except Exception:
            errors.append('OPSHUB_CREDENTIAL_KEY')
        username, separator, password = os.getenv('FLOWER_BASIC_AUTH', '').partition(':')
        if not username or not separator or len(password) < 16 or password.startswith('REPLACE_'):
            errors.append('FLOWER_BASIC_AUTH')
        if not settings.OPSHUB_DJANGO_UI_ENABLED or not settings.OPSHUB_PDF_ASYNC:
            errors.append('runtime feature flags')
        if settings.OPSHUB_HARDENED_RUNTIME:
            from config.hardening import errors as hardened_errors
            errors.extend(hardened_errors())
        if errors:
            raise CommandError('Configure valid runtime values: ' + ', '.join(errors))
        self.stdout.write('Runtime credential validation passed.')
