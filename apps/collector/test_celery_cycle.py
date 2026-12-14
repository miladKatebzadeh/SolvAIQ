import os
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from .celery_cycle import collect_cycle, collection_lock
from .models import CollectorCycle


@override_settings(OPSHUB_COLLECTOR_BACKEND='celery')
class CollectorCycleTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': ''})
        env.start()
        self.addCleanup(env.stop)
        self.session = connection.connection
        lock = patch('apps.collector.celery_cycle.collection_lock')
        self.lock = lock.start()
        self.addCleanup(lock.stop)
        self.lock.return_value.__enter__.return_value = self.session
        collector_patch = patch('apps.collector.tasks.StandaloneCollectorDaemon')
        self.collector = collector_patch.start()
        self.addCleanup(collector_patch.stop)
        self.collector.scrape_interval.return_value = 15

    def test_cycle_collects_syncs_and_never_remediates(self):
        with patch('apps.incidents.services.sync_incidents_from_telemetry') as sync, patch(
            'apps.mcp.diagnostics.monitor_incident_daemon') as remediation:
            collect_cycle.run()
            collect_cycle.run()
            self.collector.collect_docker_data.assert_called_once()
            self.collector.collect_jenkins_data.assert_called_once()
            self.collector.collect_prometheus_data.assert_called_once()
            sync.assert_called_once()
            remediation.assert_not_called()
        state = CollectorCycle.objects.get(pk=1)
        self.assertEqual(state.status, 'finished')
        self.assertGreater(state.next_due, timezone.now())

    def test_lock_contention_skips_cycle(self):
        self.lock.return_value.__enter__.return_value = None
        collect_cycle.run()
        self.collector.collect_docker_data.assert_not_called()
        self.assertFalse(CollectorCycle.objects.exists())

    def test_failed_step_does_not_block_remaining_steps(self):
        self.collector.collect_docker_data.side_effect = RuntimeError('test')
        with patch('apps.incidents.services.sync_incidents_from_telemetry') as sync:
            collect_cycle.run()
            sync.assert_called_once()
        self.collector.collect_jenkins_data.assert_called_once()
        self.assertEqual(CollectorCycle.objects.get(pk=1).failed_steps, ['docker'])

    def test_expired_running_marker_recovered(self):
        CollectorCycle.objects.create(pk=1, status='running', next_due=timezone.now() - timedelta(seconds=1))
        with patch('apps.incidents.services.sync_incidents_from_telemetry'):
            collect_cycle.run()
        self.assertEqual(CollectorCycle.objects.get(pk=1).status, 'finished')

    def test_legacy_command_blocked(self):
        with self.assertRaises(CommandError):
            call_command('collect_telemetry')

    def test_hosted_and_local_modes_skip_task(self):
        with patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': 'workspace'}):
            collect_cycle.run()
        with override_settings(OPSHUB_COLLECTOR_BACKEND='local'):
            collect_cycle.run()
        self.lock.assert_not_called()
