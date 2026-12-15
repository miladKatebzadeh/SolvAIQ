import json
from datetime import timedelta
from io import StringIO

from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.collector.anomaly import record
from apps.collector.forecast import forecast
from apps.collector.models import DockerBaseline


def series():
    return [dict(observed_epoch=t, cpu_percent=20 + t, mem_usage_mb=100 - t)
            for t in (0, 2, 12, 30, 45, 57, 75, 90)]


class TrendTests(TestCase):
    def test_irregular_times_outlier_and_limits(self):
        rows = series()
        rows[3]['cpu_percent'] = 900
        result = forecast(rows, 90, 91, 60, dict(cpu_percent=140, mem_usage_mb=8))
        self.assertEqual(result['status'], 'ready')
        cpu = result['metrics']['cpu_percent']
        self.assertEqual(cpu['predicted'], 170)
        self.assertEqual(cpu['crossing_seconds'], 30)
        memory = result['metrics']['mem_usage_mb']
        self.assertEqual(memory['predicted'], 0)
        self.assertEqual(memory['limit_status'], 'already_at_or_above')

    def test_flat(self):
        rows = series()
        for row in rows:
            row['cpu_percent'] = 0
        cpu = forecast(rows, 90, 90, 30, {'cpu_percent': 1})['metrics']['cpu_percent']
        self.assertEqual(cpu['limit_status'], 'below_at_horizon')
        self.assertEqual(cpu['predicted'], 0)

    def test_reject_stale_and_excess_extrapolation(self):
        for now, horizon, status in [(89, 60, 'invalid'), (140, 60, 'stale'),
                                     (95, 5, 'stale'), (90, 91, 'insufficient_span')]:
            self.assertEqual(forecast(series(), 90, now, horizon, {})['status'], status)

    def test_invalid_input(self):
        for key, value in [('observed_epoch', 0), ('cpu_percent', float('nan')),
                           ('mem_usage_mb', -2)]:
            rows = series()
            rows[1][key] = value
            self.assertEqual(forecast(rows, 90, 90, 30, {})['status'], 'invalid')
        for seconds, limit in [(0, 1), (3601, 1), (60, float('inf')), (60, -1)]:
            with self.assertRaises(ValueError):
                forecast(series(), 90, 90, seconds, {'cpu_percent': limit})


@override_settings(OPSHUB_STATISTICAL_ANOMALY_ENABLED=True, OPSHUB_FORECAST_ENABLED=True)
class ForecastCommandTests(TestCase):
    def report(self):
        out = StringIO()
        call_command('forecast_docker', container='api', stdout=out)
        return json.loads(out.getvalue())

    def test_upgrade_and_reset(self):
        start = timezone.now() - timedelta(seconds=270)
        def add(i, identity='a:0'):
            record('api', identity, dict(timestamp=start + timedelta(seconds=i * 10),
                                         cpu_percent=i, mem_usage_mb=100))
        with override_settings(OPSHUB_FORECAST_ENABLED=False):
            for i in range(18):
                add(i)
            with self.assertRaises(CommandError):
                self.report()
        for i in range(18, 25):
            add(i)
        self.assertEqual(self.report()['status'], 'warming')
        add(25)
        with self.assertNumQueries(1):
            report = self.report()
        self.assertEqual(report['samples'], 8)
        self.assertAlmostEqual(report['metrics']['cpu_percent']['predicted'], 31)
        self.assertEqual(len(DockerBaseline.objects.get().history), 25)
        add(26, 'a:1')
        self.assertEqual(self.report()['samples'], 1)

    def test_missing_baseline(self):
        with self.assertRaises(CommandError):
            self.report()
