"""Offline, redacted deployment preflight checks (no network or provider calls)."""
import os
from urllib.parse import urlsplit

from django.conf import settings


def strong(value, minimum=32):
    return (isinstance(value, str) and minimum <= len(value) <= 4096
            and value.isascii() and all(33 <= ord(c) <= 126 for c in value)
            and len(set(value)) >= 12
            and not value.lower().startswith(('replace_', 'dev-only', 'example', 'changeme')))


def errors():
    failures = []
    if not settings.OPSHUB_HARDENED_RUNTIME:
        failures.append('OPSHUB_HARDENED_RUNTIME')
    if os.getenv('OPSHUB_CHROMA_TLS') != '1':
        failures.append('OPSHUB_CHROMA_TLS')
    if settings.DEBUG:
        failures.append('DJANGO_DEBUG')
    if not settings.ALLOWED_HOSTS or any('*' in host or host.startswith('.') for host in settings.ALLOWED_HOSTS):
        failures.append('DJANGO_ALLOWED_HOSTS')
    for value in settings.CORS_ALLOWED_ORIGINS:
        try:
            parsed = urlsplit(value)
            if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or parsed.path or parsed.query or parsed.fragment):
                failures.append('CORS_ALLOWED_ORIGINS')
                break
        except ValueError:
            failures.append('CORS_ALLOWED_ORIGINS')
            break
    creds = {'DJANGO_SECRET_KEY': settings.SECRET_KEY,
             'OPSHUB_API_KEY': os.getenv('OPSHUB_API_KEY', ''),
             'DB_PASSWORD': settings.DATABASES['default'].get('PASSWORD', ''),
             'OPSHUB_CREDENTIAL_KEY': os.getenv('OPSHUB_CREDENTIAL_KEY', '')}
    # This is a format/diversity sanity check, not an entropy estimator.
    for name, value in creds.items():
        if not strong(value):
            failures.append(name)
    if len(set(creds.values())) != len(creds):
        failures.append('distinct runtime credentials')
    from apps.mcp.secrets import credential_cipher
    try:
        if credential_cipher() is None:
            failures.append('OPSHUB_CREDENTIAL_KEY')
    except Exception:
        failures.append('OPSHUB_CREDENTIAL_KEY')
    if settings.DATABASES['default']['ENGINE'] != 'django.db.backends.postgresql':
        failures.append('PostgreSQL required')
    # This readiness profile is deliberately non-executing.
    for flag in ('OPSHUB_REMEDIATION_EXECUTION_ENABLED', 'OPSHUB_HEALING_POLICY_ENABLED',
                 'OPSHUB_CONFIG_ROLLBACK_ENABLED'):
        if getattr(settings, flag, False):
            failures.append(flag + ' must be off for preflight')
    if os.getenv('OPSHUB_WORKSPACE_ID'):
        failures.append('local deployment only')
    return sorted(set(failures))
