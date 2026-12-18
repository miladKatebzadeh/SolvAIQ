"""Optionally create the first local administrator after database migration."""
import os

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction


class Command(BaseCommand):
    help = 'Create the initial administrator once using private bootstrap environment values.'

    def handle(self, *args, **options):
        username = os.environ.get('OPSHUB_BOOTSTRAP_ADMIN_USERNAME', '').strip()
        password = os.environ.get('OPSHUB_BOOTSTRAP_ADMIN_PASSWORD', '')
        if not username and not password:
            self.stdout.write('Administrator bootstrap not requested.')
            return

        User = get_user_model()
        with transaction.atomic():
            # Serialize concurrent bootstrap requests against the Compose database.
            if connection.vendor == 'postgresql':
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_advisory_xact_lock(%s)', [398737610204])
            if User._default_manager.filter(is_superuser=True).exists():
                self.stdout.write('Administrator already exists; no account changed.')
                return
            if not username or len(password) < 16 or password.startswith('REPLACE_'):
                raise CommandError('Set a bootstrap username and a private password of at least 16 characters.')
            username = User.normalize_username(username)
            if User._default_manager.filter(username=username).exists():
                raise CommandError('Bootstrap username already exists; choose another name. No account changed.')
            user = User(username=username, is_staff=True, is_superuser=True)
            try:
                user.full_clean(exclude=['password'])
                validate_password(password, user)
            except ValidationError as exc:
                raise CommandError('Invalid bootstrap username or password.') from exc
            user.set_password(password)
            user.save(force_insert=True)
        self.stdout.write(self.style.SUCCESS('Initial administrator created.'))
