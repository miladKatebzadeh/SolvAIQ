import json
from datetime import timedelta
from io import StringIO

from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.collector.anomaly import record
from apps.collector.isolation import evaluate
from apps.collector.models import DockerBaseline


def pair(cpu, memory):
    return dict(cpu_percent=cpu, mem_usage_mb=memory)


class ForestTests(TestCase):
    def test_constant_reference(self):
        self.assertEqual(evaluate([pair(2, 5)] * 20, pair(100, 10)),
                         {'status': 'insufficient_variation'})

    def test_single_varying_axis_and_duplicate_leaves(self):
        for points in ([pair(1, 2)] * 19 + [pair(1, 20)],
                       [pair(1, 2)] * 19 + [pair(20, 2)]):
            normal = evaluate(points, points[0])
            rare = evaluate(points, points[-1])
            self.assertEqual(normal['status'], 'normal')
            self.assertEqual(rare['status'], 'anomaly')
            self.assertEqual(rare, evaluate(points, points[-1]))
            self.assertLess(normal['score'], rare['score'])


@override_settings(OPSHUB_STATISTICAL_ANOMALY_ENABLED=True, OPSHUB_ISOLATION_FOREST_ENABLED=True)
class ForestIntegrationTests(TestCase):
    def test_separate_channels_and_held_out_query(self):
        start = timezone.now()

        def observe(i, value, identity='a:0'):
            record('api', identity, dict(pair(value, value), timestamp=start + timedelta(seconds=i)))
            return DockerBaseline.objects.get().result

        for i in range(24):
            self.assertNotIn('isolation_forest', observe(i, i if i < 20 else 9.5))
        result = observe(24, 19)
        self.assertEqual(result['status'], 'normal')
        self.assertEqual(result['isolation_forest'], evaluate(
            [pair(i, i) for i in range(20)], pair(19, 19)))
        out = StringIO()
        call_command('docker_anomalies', stdout=out)
        self.assertEqual(out.getvalue(), '')
        call_command('docker_anomalies', '--forest', stdout=out)
        self.assertEqual(json.loads(out.getvalue())['container_name'], 'api')
        with override_settings(OPSHUB_ISOLATION_FOREST_ENABLED=False):
            with self.assertRaises(CommandError):
                call_command('docker_anomalies', '--forest')
            self.assertNotIn('isolation_forest', observe(25, 9))
        self.assertEqual(observe(26, 10, 'a:1'), {'status': 'warming', 'count': 1})
