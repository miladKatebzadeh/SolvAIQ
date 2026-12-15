from unittest import TestCase

from apps.collector.anomaly import advance, usable_stats, WINDOW


def sample(cpu, mem=100):
    return {'cpu_percent': cpu, 'mem_usage_mb': mem}


class StatisticalTests(TestCase):
    def test_warmup_and_constant(self):
        h = []
        for i in range(WINDOW - 1):
            h, result = advance(h, sample(0))
            self.assertEqual(result, {'status': 'warming', 'count': i + 1})
        for _ in range(50):
            h, result = advance(h, sample(0))
            self.assertEqual(len(h), WINDOW)
            self.assertEqual(result['status'], 'normal')

    def test_drop_and_independent_memory(self):
        _, result = advance([sample(20)] * 24, sample(10))
        self.assertEqual(result['status'], 'anomaly')
        self.assertEqual(result['metrics']['cpu_percent']['z_score'], -10)
        self.assertFalse(result['metrics']['mem_usage_mb']['spike'])

    def test_sustained_small_change(self):
        _, result = advance([sample(10)] * 20 + [sample(12)] * 4, sample(12))
        metric = result['metrics']['cpu_percent']
        self.assertFalse(metric['spike'])
        self.assertTrue(metric['shift'])
        self.assertAlmostEqual(metric['ewma'], 12 - 2 * 0.7 ** 5)

    def test_varying_reference(self):
        _, result = advance([sample(8), sample(12)] * 10 + [sample(10)] * 4, sample(18))
        metric = result['metrics']['cpu_percent']
        self.assertAlmostEqual(metric['z_score'], 8 / (80 / 19) ** .5)
        self.assertTrue(metric['spike'])

    def test_invalid(self):
        for value in (float('nan'), float('inf'), -1, None, True, '10'):
            with self.assertRaises(ValueError):
                advance([], sample(value))

    def test_docker_counter_reset(self):
        stats = {'cpu_stats': {'cpu_usage': {'total_usage': 8}, 'system_cpu_usage': 100},
                 'precpu_stats': {'cpu_usage': {'total_usage': 8}, 'system_cpu_usage': 90},
                 'memory_stats': {'usage': 0}}
        self.assertTrue(usable_stats(stats))
        stats['cpu_stats']['cpu_usage']['total_usage'] = 7
        self.assertFalse(usable_stats(stats))
        self.assertFalse(usable_stats({}))
