import os
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.test import SimpleTestCase, override_settings

from apps.mcp.secrets import encrypt_secret
from config.hardening import errors, strong
from config.permissions import OptionalAPIKey


class HardeningTests(SimpleTestCase):
    def test_api_key_missing_denied_in_both_modes(self):
        request = SimpleNamespace(headers={})
        with patch.dict(os.environ, OPSHUB_API_KEY=''):
            with override_settings(OPSHUB_HARDENED_RUNTIME=True):
                self.assertFalse(OptionalAPIKey().has_permission(request, None))
            with override_settings(OPSHUB_HARDENED_RUNTIME=False):
                self.assertFalse(OptionalAPIKey().has_permission(request, None))
        with patch.dict(os.environ, OPSHUB_API_KEY='test-key' * 5):
            request.headers = {'X-API-Key': 'wrong'}
            self.assertFalse(OptionalAPIKey().has_permission(request, None))
            request.headers = {'X-API-Key': 'test-key' * 5}
            self.assertTrue(OptionalAPIKey().has_permission(request, None))

    @override_settings(OPSHUB_HARDENED_RUNTIME=True)
    def test_legacy_encryption_fallback_denied(self):
        with patch.dict(os.environ, OPSHUB_CREDENTIAL_KEY=''):
            with self.assertRaises(ValueError):
                encrypt_secret('test-only-value')
        with patch.dict(os.environ, OPSHUB_CREDENTIAL_KEY=Fernet.generate_key().decode()):
            self.assertTrue(encrypt_secret('test-only-value').startswith('enc:v2:'))

    @override_settings(OPSHUB_HARDENED_RUNTIME=True, DEBUG=True, ALLOWED_HOSTS=['*'],
                       CORS_ALLOWED_ORIGINS=['http://example.test'],
                       OPSHUB_REMEDIATION_EXECUTION_ENABLED=True)
    def test_preflight_reports_names_not_credentials(self):
        with patch.dict(os.environ, OPSHUB_API_KEY='REPLACE_FAKE_TEST_SECRET'):
            found = errors()
        for name in ('DJANGO_DEBUG', 'DJANGO_ALLOWED_HOSTS', 'CORS_ALLOWED_ORIGINS',
                     'OPSHUB_API_KEY', 'OPSHUB_REMEDIATION_EXECUTION_ENABLED must be off for preflight'):
            self.assertIn(name, found)
        self.assertNotIn('REPLACE_FAKE_TEST_SECRET', str(found))
        self.assertFalse(strong('x'*64))
        self.assertFalse(strong('REPLACE_' + 'abcdefghijklmno'*3))
