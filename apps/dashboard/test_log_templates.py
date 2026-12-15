import json
from importlib.util import find_spec
from io import StringIO
from unittest import skipUnless
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import TestCase

from apps.collector.log_templates import mine, MAX_CHARS
from apps.collector.models import DockerMetric


class TemplateTests(TestCase):
    def test_missing_sample_and_bounds(self):
        for recent in (0, 20, 5):
            with self.assertRaises(CommandError):
                call_command('mine_log_templates', container='api', recent=recent)
        DockerMetric.objects.create(container_name='api', container_logs='Unable to read logs (Timeout)')
        with self.assertRaises(CommandError):
            call_command('mine_log_templates', container='api')

    def test_missing_dependency(self):
        DockerMetric.objects.create(container_name='api', container_logs='INFO ready')
        with patch('apps.collector.management.commands.mine_log_templates.mine', side_effect=ImportError):
            with self.assertRaisesRegex(CommandError, 'requirements-drain3'):
                call_command('mine_log_templates', container='api')


@skipUnless(find_spec('drain3'), 'Install requirements-drain3.txt for template mining')
class DrainTests(TestCase):
    def test_frozen_reference(self):
        sample = 'INFO started web\nINFO started api\nERROR database refused 42\nERROR database refused 99'
        report = mine(sample, 3)
        self.assertEqual(report, mine(sample, 3))
        self.assertEqual(report['templates'], [
            dict(status='known', error=False, template='info started <var>', count=1),
            dict(status='new', error=True, template='error database refused <var>', count=2)])

    def test_no_reference(self):
        self.assertEqual(mine('ERROR timeout')['templates'][0]['status'], 'unclassified')
        self.assertEqual(mine('  ')['templates'], [])

    def test_limits(self):
        report = mine('x' * MAX_CHARS + '\nINFO ready' * 30)
        self.assertTrue(report['truncated'])
        self.assertEqual(report['reference_lines'], 15)
        self.assertEqual(report['recent_lines'], 5)
        self.assertTrue(mine('a ' * 80)['truncated'])

    def test_command_isolated_read_only(self):
        DockerMetric.objects.create(container_name='db', container_logs='fatal panic')
        DockerMetric.objects.create(container_name='api', container_logs='critical failure')
        DockerMetric.objects.create(container_name='api', container_logs=(
            'INFO ready\nERROR user@email.test 10.1.2.3 Bearer abc123 password=secret'))
        out = StringIO()
        with self.assertNumQueries(1):
            call_command('mine_log_templates', container='api', recent=1, stdout=out)
        result = json.loads(out.getvalue())
        self.assertEqual(result['templates'], [dict(status='new', error=True, count=1,
                         template='error <var> <var> <var> <var> <var>')])
