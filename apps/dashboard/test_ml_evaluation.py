import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.collector.anomaly import record
from apps.collector.ml_evaluation import drift, evaluate
from apps.collector.models import DockerBaseline


def sample(cpu, memory=100, **kwargs):
    return dict(cpu_percent=cpu, mem_usage_mb=memory, **kwargs)


class EvaluationTests(TestCase):
    def test_drift_ties_and_independent_metrics(self):
        rows = [sample(1)] * 14 + [sample(2)] * 6
        self.assertEqual(drift(rows[:-1])['status'], 'warming')
        metrics = drift(rows)['metrics']
        self.assertEqual(metrics['cpu_percent']['ks'], 0.6)
        self.assertTrue(metrics['cpu_percent']['flagged'])
        self.assertFalse(metrics['mem_usage_mb']['flagged'])

    def test_holdout_and_persistence(self):
        rows = [sample(i, observed_epoch=i * 10) for i in range(10)]
        rows[-1]['cpu_percent'] += 4
        result = evaluate(rows)['forecast']
        self.assertEqual(result['scored'], 2)
        cpu = result['metrics']['cpu_percent']
        self.assertEqual(cpu['theil_sen']['mae'], 2)
        self.assertAlmostEqual(cpu['theil_sen']['rmse'], 8 ** 0.5)
        self.assertEqual(cpu['persistence']['mae'], 3)
        self.assertEqual(result['metrics']['mem_usage_mb']['theil_sen']['mae'], 0)

    def test_missing_times_and_labels(self):
        report = evaluate([sample(10)] * 25)
        self.assertIsNone(report['forecast']['metrics']['cpu_percent']['theil_sen'])
        for scores in report['classification'].values():
            self.assertEqual(scores['scored'], 0)
            self.assertIsNone(scores['precision'])
            self.assertIsNone(scores['recall'])
            self.assertIsNone(scores['f1'])

    def test_label_counts_and_forest_abstention(self):
        rows = [sample(10, anomaly=False)] * 24 + [sample(90, anomaly=True)]
        report = evaluate(rows)
        self.assertEqual(report['labeled'], 25)
        scores = report['classification']
        self.assertEqual(scores['statistical']['tp'], 1)
        self.assertEqual(scores['statistical']['f1'], 1)
        self.assertEqual(scores['isolation_forest']['scored'], 0)
        rows[0] = sample(90)
        self.assertEqual(evaluate(rows)['classification']['isolation_forest']['tp'], 1)

    def test_confusion_matrix(self):
        rows = [sample(10)] * 24 + [sample(10, anomaly=True), sample(10, anomaly=False),
                                    sample(30, anomaly=False), sample(30, anomaly=True)]
        scores = evaluate(rows)['classification']['statistical']
        self.assertEqual([scores[k] for k in ('tp', 'fp', 'tn', 'fn')], [1] * 4)
        self.assertEqual(scores['f1'], 0.5)

    def test_invalid_inputs(self):
        for rows in ([], [sample(1)] * 501, [sample(float('nan'))], [sample(True)],
                     [sample(1, anomaly=1)], [sample(1, observed_epoch=2)] * 2,
                     [sample(1, observed_epoch=2), sample(2, observed_epoch=8000)]):
            with self.assertRaises(ValueError):
                evaluate(rows)

    def test_stdin_no_database(self):
        out = StringIO()
        with self.assertNumQueries(0), patch('sys.stdin', StringIO(json.dumps([sample(1)]))):
            call_command('evaluate_telemetry', '--stdin-json', stdout=out)
        self.assertEqual(json.loads(out.getvalue())['samples'], 1)
        for raw in ('{', ' ' * 262145):
            with patch('sys.stdin', StringIO(raw)), self.assertRaises(CommandError):
                call_command('evaluate_telemetry', '--stdin-json')

    @override_settings(OPSHUB_STATISTICAL_ANOMALY_ENABLED=True, OPSHUB_DRIFT_ENABLED=True)
    def test_collection_and_command(self):
        start = timezone.now()
        for i in range(20):
            record('web', 'a:0', dict(sample(1 if i < 10 else 10),
                                      timestamp=start + timedelta(seconds=i)))
        row = DockerBaseline.objects.get()
        self.assertEqual(row.result['status'], 'warming')
        self.assertTrue(row.result['drift']['metrics']['cpu_percent']['flagged'])
        out = StringIO()
        with self.assertNumQueries(1):
            call_command('evaluate_telemetry', '--container', 'web', stdout=out)
        self.assertEqual(json.loads(out.getvalue())['drift'], row.result['drift'])
        with override_settings(OPSHUB_DRIFT_ENABLED=False):
            record('web', 'a:0', dict(sample(1), timestamp=start + timedelta(seconds=20)))
        self.assertNotIn('drift', DockerBaseline.objects.get().result)
