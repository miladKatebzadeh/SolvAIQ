import os
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from apps.mcp.models import MCPTool
from apps.mcp.secrets import encrypt_secret


class BoundaryTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, OPSHUB_API_KEY='a'*40, OPSHUB_ADMIN_KEY='b'*40,
                         OPSHUB_WORKSPACE_ID='', OPSHUB_UI_ALLOWED_ENDPOINTS='{}')
        env.start()
        self.addCleanup(env.stop)
        self.operator = APIClient(HTTP_X_API_KEY='a'*40, HTTP_X_OPSHUB_ADMIN_KEY='b'*40)

    def test_no_key_no_access(self):
        with patch.dict(os.environ, OPSHUB_API_KEY=''):
            for path in ('/api/infrastructure/telemetry/', '/api/incidents/', '/api/knowledge/documents/', '/api/mcp/settings/'):
                self.assertEqual(APIClient().get(path).status_code, 403, path)

    def test_key_separation(self):
        client = APIClient(HTTP_X_API_KEY='a'*40)
        self.assertEqual(client.get('/api/mcp/settings/').status_code, 403)
        self.assertEqual(client.get('/api/mcp/tools/').status_code, 403)
        self.assertEqual(client.post('/api/mcp/chat/', {'message': 'check', 'remediate': True},
                                     format='json').status_code, 403)
        self.assertEqual(self.operator.get('/api/mcp/settings/').status_code, 200)
        with patch.dict(os.environ, OPSHUB_ADMIN_KEY='a'*40):
            self.assertEqual(APIClient(HTTP_X_API_KEY='a'*40, HTTP_X_OPSHUB_ADMIN_KEY='a'*40)
                             .get('/api/mcp/settings/').status_code, 403)

    def test_draft_still_cannot_execute_for_operator(self):
        tool = MCPTool.objects.create(name='draft-test', status='draft')
        with patch('apps.mcp.views.MCPSandboxExecutor.execute_tool_safe') as execute:
            self.assertEqual(self.operator.post(f'/api/mcp/tools/{tool.pk}/run/',
                             {'target': 'worker'}).status_code, 400)
            execute.assert_not_called()

    def test_disallowed_target_and_overrides(self):
        with patch('apps.mcp.views.probe_settings') as probe:
            for payload in ({'service': 'jenkins'}, {'service': 'jenkins', 'jenkins_url': 'https://invalid.test'}):
                self.assertEqual(self.operator.post('/api/mcp/settings/test/', payload, format='json').status_code, 400)
            probe.assert_not_called()
        self.assertEqual(self.operator.post('/api/mcp/settings/', {'jenkins_url': 'https://invalid.test'},
                                            format='json').status_code, 400)
        self.assertEqual(self.operator.get('/api/mcp/settings/models/?host=invalid').status_code, 400)

    def test_no_legacy_writes(self):
        with patch.dict(os.environ, OPSHUB_CREDENTIAL_KEY=''):
            with self.assertRaises(ValueError):
                encrypt_secret('placeholder')

    def test_secret_upgrade_is_atomic_and_dry_by_default(self):
        import io
        from cryptography.fernet import Fernet
        from django.core.management import call_command
        from django.core.management.base import CommandError
        from apps.mcp.models import SystemSetting
        from apps.mcp.secrets import decrypt_secret
        with patch.dict(os.environ, OPSHUB_CREDENTIAL_KEY=Fernet.generate_key().decode()):
            first = SystemSetting.objects.create(key='jenkins_token', value='fixture-value')
            output = io.StringIO()
            call_command('migrate_setting_secrets', stdout=output)
            first.refresh_from_db()
            self.assertEqual(first.value, 'fixture-value')
            broken = SystemSetting.objects.create(key='langfuse_secret_key', value='enc:v1:invalid')
            with self.assertRaises(CommandError):
                call_command('migrate_setting_secrets', apply=True, stdout=output)
            first.refresh_from_db()
            self.assertEqual(first.value, 'fixture-value')
            broken.delete()
            call_command('migrate_setting_secrets', apply=True, stdout=output)
            first.refresh_from_db()
            self.assertTrue(first.value.startswith('enc:v2:'))
            self.assertEqual(decrypt_secret(first.value), 'fixture-value')
            self.assertNotIn('fixture-value', output.getvalue())
