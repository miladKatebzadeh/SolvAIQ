import os
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from .telemetry_cache import snapshot, invalidate, KEY


@override_settings(OPSHUB_TELEMETRY_CACHE_URL='redis://cache:6379/0')
class TelemetryCacheTests(SimpleTestCase):
    def test_json_roundtrip_and_invalidation(self):
        redis = Mock()
        data = {'generated_at': timezone.now().replace(microsecond=0), 'sources': [], 'containers': [],
            'builds': [], 'metrics': [], 'open_incidents': 2}
        load = Mock(return_value=data)
        redis.get.return_value = None
        with patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': ''}), patch(
            'apps.dashboard.telemetry_cache.client', return_value=redis):
            self.assertEqual(snapshot(load), data)
            redis.get.return_value = redis.set.call_args.args[1]
            self.assertEqual(snapshot(load), data)
            load.assert_called_once()
            invalidate()
        redis.delete.assert_called_once_with(KEY)

    def test_outage_falls_back_to_sql(self):
        load = Mock(return_value={'ok': True})
        with patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': ''}), patch(
            'apps.dashboard.telemetry_cache.client', side_effect=ConnectionError):
            self.assertEqual(snapshot(load), {'ok': True})
        load.assert_called_once()

    def test_hosted_runtime_bypasses_cache(self):
        with patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': 'workspace'}), patch(
            'apps.dashboard.telemetry_cache.client') as client:
            self.assertEqual(snapshot(lambda: {'ok': True}), {'ok': True})
            client.assert_not_called()
