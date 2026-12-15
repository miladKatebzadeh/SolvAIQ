import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.collector.anomaly import record
from apps.collector.models import DockerBaseline
from apps.collector.predictive_alerts import parse_limits


@override_settings(OPSHUB_STATISTICAL_ANOMALY_ENABLED=True, OPSHUB_FORECAST_ENABLED=True,
                   OPSHUB_PREDICTIVE_ALERTS_ENABLED=True, OPSHUB_PREDICTIVE_SECONDS=60,
                   OPSHUB_PREDICTIVE_LIMITS={'web': {'cpu_percent': 12, 'mem_usage_mb': 500}})
class PredictiveTests(TestCase):
    def setUp(self):
        self.start = timezone.now().replace(microsecond=0)
        clock = patch('django.utils.timezone.now', return_value=self.start)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def observe(self, i, name='web', identity='a:0', delay=0, cpu=None):
        at = self.start + timedelta(seconds=i * 10)
        self.clock.return_value = at + timedelta(seconds=delay)
        record(name, identity, dict(timestamp=at, cpu_percent=i if cpu is None else cpu,
                                    mem_usage_mb=100))

    def report(self, **options):
        out = StringIO()
        call_command('predictive_alerts', stdout=out, **options)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_transition_duplicate_and_actual_breach(self):
        with self.assertLogs('apps.collector.predictive_alerts', level='WARNING') as logs:
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                for i in range(8):
                    self.observe(i)
                self.assertEqual(self.report(), [])
                self.assertEqual(self.report(include_pending=True)[0]['status'], 'pending')
                self.observe(8)
                self.observe(8)
                self.observe(9)
                with self.assertNumQueries(1):
                    alert, = self.report()
                self.assertEqual(alert['metric'], 'cpu_percent')
                self.assertEqual(alert['crossing_at'], self.start.timestamp() + 120)
                self.assertEqual(alert['predicted'], 15)
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(len(logs.output), 1)
        self.observe(10, cpu=12)
        self.assertEqual(self.report(include_pending=True), [])

    def test_expiration_and_configuration_change(self):
        for i in range(9):
            self.observe(i)
        with override_settings(OPSHUB_PREDICTIVE_SECONDS=50):
            self.assertEqual(self.report(), [])
            self.observe(9)
            self.assertEqual(self.report(include_pending=True)[0]['status'], 'pending')
        self.clock.return_value = self.start + timedelta(seconds=120)
        self.assertEqual(self.report(include_pending=True), [])

    def test_expiration_without_another_sample(self):
        for i in range(9):
            self.observe(i)
        self.assertEqual(len(self.report()), 1)
        self.clock.return_value += timedelta(seconds=30)
        self.assertEqual(self.report(), [])

    def test_stale_and_restart(self):
        for i in range(8):
            self.observe(i)
        self.observe(8, delay=31)
        self.assertEqual(self.report(include_pending=True), [])
        self.observe(12, identity='b:0')
        self.assertEqual(self.report(include_pending=True), [])

    def test_isolation_and_disabled(self):
        for i in range(9):
            self.observe(i, name='other')
        self.assertNotIn('predictive_alerts', DockerBaseline.objects.get().result)
        with override_settings(OPSHUB_PREDICTIVE_ALERTS_ENABLED=False):
            self.observe(9)
            self.assertNotIn('predictive_alerts', DockerBaseline.objects.get(container_name='web').result)
            with self.assertRaises(CommandError):
                self.report()

    def test_limits(self):
        for value in ['{}', '[]', '{"web":{}}', '{"web":{"cpu_percent":true}}',
                      '{"web":{"cpu_percent":NaN}}', '{"web":{"mem_usage_mb":-1}}',
                      '{"web":{"unknown":1}}']:
            with self.assertRaises(ValueError):
                parse_limits(value)
        self.assertEqual(parse_limits('{"db":{"mem_usage_mb":50}}'), {'db': {'mem_usage_mb': 50}})

    def test_rollback_does_not_publish(self):
        for i in range(8):
            self.observe(i)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with transaction.atomic():
                self.observe(8)
                transaction.set_rollback(True)
        self.assertEqual(callbacks, [])
        self.assertEqual(self.report(include_pending=True)[0]['status'], 'pending')

    @override_settings(OPSHUB_PREDICTIVE_LIMITS={'web': {'mem_usage_mb': 220}})
    def test_memory_only(self):
        for i in range(9):
            at = self.start + timedelta(seconds=i * 10)
            self.clock.return_value = at
            record('web', 'a:0', dict(timestamp=at, cpu_percent=30, mem_usage_mb=100 + 10 * i))
        alert, = self.report(container='web')
        self.assertEqual(alert['metric'], 'mem_usage_mb')
        self.assertEqual(alert['predicted'], 240)
        self.assertEqual(self.report(container='db'), [])
