import json
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.collector.anomaly import record
from apps.collector.models import DockerBaseline, DockerMetric
from apps.collector.tasks import StandaloneCollectorDaemon


@override_settings(OPSHUB_STATISTICAL_ANOMALY_ENABLED=True)
class BaselineTests(TestCase):
    def test_command_and_reset(self):
        start = timezone.now()
        def observe(i, identity='a:0'):
            record('api', identity, dict(timestamp=start + timedelta(seconds=i),
                   cpu_percent=10, mem_usage_mb=500 if i == 24 else 10))
        for i in range(25):
            observe(i)
        observe(24)
        observe(2)
        out = StringIO()
        call_command('docker_anomalies', stdout=out)
        self.assertTrue(json.loads(out.getvalue())['result']['metrics']['mem_usage_mb']['spike'])
        observe(25, 'b:0')
        self.assertEqual(DockerBaseline.objects.get().result['count'], 1)
        observe(26, 'b:0')
        observe(8000, 'b:0')
        self.assertEqual(len(DockerBaseline.objects.get().history), 1)

    @patch('apps.collector.tasks._docker_api', return_value='http://docker.test')
    @patch('apps.collector.tasks.requests.get')
    def test_collector_opt_in(self, get, api):
        def collect(stats):
            listing = [{'Id': 'abc', 'Names': ['/web'], 'State': 'running'}]
            get.side_effect = [Mock(**{'json.return_value': listing}),
                               Mock(**{'json.return_value': {}}), Mock(content=b''),
                               Mock(**{'json.return_value': stats})]
            StandaloneCollectorDaemon.collect_docker_data()
        stats = {'cpu_stats': {'cpu_usage': {'total_usage': 9}, 'system_cpu_usage': 100},
                 'precpu_stats': {'cpu_usage': {'total_usage': 8}, 'system_cpu_usage': 90},
                 'memory_stats': {'usage': 1048576}}
        with override_settings(OPSHUB_STATISTICAL_ANOMALY_ENABLED=False):
            collect(stats)
        self.assertEqual(DockerMetric.objects.get().cpu_percent, 10)
        collect({})
        self.assertFalse(DockerBaseline.objects.exists())
        collect(stats)
        self.assertEqual(DockerBaseline.objects.get().history,
                         [{'cpu_percent': 10, 'mem_usage_mb': 1}])
        with patch('apps.collector.anomaly.record', side_effect=ValueError):
            stats['memory_stats']['usage'] *= 2
            collect(stats)
        self.assertEqual(DockerMetric.objects.get().mem_usage_mb, 2)
