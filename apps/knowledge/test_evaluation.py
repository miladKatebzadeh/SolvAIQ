import io
import json
import math
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from apps.knowledge.evaluation import (EvaluationError, document_ranking, evaluate,
    parse_dataset, percentile, score)
from apps.knowledge.models import KnowledgeCollection, KnowledgeDocument


def case(key='q1', query='OOM memory', labels=None):
    return {'id': key, 'query': query, 'incident_family': 'container_runtime',
        'relevance': [{'document_id': 42, 'grade': 3}] if labels is None else labels}


def raw(*cases):
    return json.dumps({'version': 1, 'cases': list(cases)}, ensure_ascii=False).encode()


def response(*ids, source='postgres_fallback'):
    return {'results': [{'document_id': pk, 'text': 'PRIVATE DOCUMENT TEXT'} for pk in ids],
        'source': source}


class MetricTests(SimpleTestCase):
    def test_known_graded_metrics_and_duplicate_chunks(self):
        ranking = document_ranking(response(99, 42, 42, 57)['results'], 3)
        self.assertEqual(ranking, [99, 42, 57])
        result = score(ranking, {42: 3, 57: 1}, 3)
        self.assertAlmostEqual(result['precision'], 2/3)
        self.assertEqual(result['recall'], 1)
        self.assertEqual(result['mrr'], .5)
        self.assertAlmostEqual(result['ndcg'], (7/math.log2(3)+1/2)/(7+1/math.log2(3)))
        self.assertEqual(score([], {42: 3}, 5), dict.fromkeys(('precision','recall','mrr','ndcg'), 0.0))
        self.assertEqual(score([42], {42: 3, 57: 2}, 5)['precision'], .2)
        self.assertEqual(score([42], {42: 3, 57: 2}, 5)['recall'], .5)

    def test_explicit_negatives_and_percentiles(self):
        self.assertEqual(score([], {}, 5), {'abstained': True})
        self.assertEqual(score([42], {}, 5), {'abstained': False})
        self.assertEqual(percentile([1,2,3,4,5], .95), 5)
        self.assertEqual(percentile([1,2,3,4], .5), 2)
        self.assertIsNone(percentile([], .95))

    def test_strict_dataset_validation(self):
        parsed, digest = parse_dataset(raw(case()))
        self.assertEqual(parsed[0]['relevance'], {42:3})
        self.assertEqual(len(digest), 64)
        for invalid in [
            b'{"version":1,"version":1,"cases":[]}', b'not json',
            raw(), raw(case(),case()),
            raw(case(query=' ')), raw(case(key='bad key')),
            raw({**case(), 'incident_family': 'unknown'}),
            raw({**case(), 'extra': 'x'}),
            raw(case(labels=[{'document_id':True,'grade':1}])),
            raw(case(labels=[{'document_id':42,'grade':True}])),
            raw(case(labels=[{'document_id':42,'grade':0}])),
            raw(case(labels=[{'document_id':42,'grade':1}]*2)),
            b' '*(1024*1024+1),
        ]:
            with self.subTest(invalid=invalid[:100]), self.assertRaises(EvaluationError):
                parse_dataset(invalid)

    def test_paired_quality_latency_and_no_content_disclosure(self):
        cases, _ = parse_dataset(raw(case(query='PRIVATE QUERY'), case('negative', 'irrelevant', [])))
        order = []
        def retrieve(query, **kwargs):
            order.append(kwargs['advanced'])
            self.assertFalse(kwargs['use_vector'])
            self.assertEqual(kwargs['limit'], 4)
            if query == 'irrelevant':
                return response(source='none') if kwargs['advanced'] else response(99)
            return response(42,42) if kwargs['advanced'] else response(99,42)
        result = evaluate(cases, retrieve, k=2, repeats=2)
        self.assertEqual(order,[False,True,True,False,True,False,False,True])
        self.assertEqual(result['paired_cases'],2)
        self.assertEqual(result['bm25_minus_legacy']['mrr'],.5)
        self.assertEqual(result['bm25_minus_legacy']['negative_abstention_rate'],1)
        self.assertEqual(result['summary']['bm25']['latency_ms']['samples'],4)
        self.assertNotIn('PRIVATE',json.dumps(result))
        self.assertEqual(result['cases'][0]['bm25']['ranking'],[42])

    def test_failure_not_silently_scored_and_instability_reported(self):
        cases, _ = parse_dataset(raw(case()))
        calls = {True:0,False:0}
        def retrieve(query, **kwargs):
            mode = kwargs['advanced']
            calls[mode] += 1
            if not mode:
                raise RuntimeError('SECRET exception')
            return response(42 if calls[mode]==1 else 99)
        report = evaluate(cases, retrieve,k=1,repeats=2)
        self.assertEqual(report['paired_cases'],0)
        self.assertIsNone(report['bm25_minus_legacy']['mrr'])
        self.assertIsNone(report['summary']['legacy']['recall'])
        self.assertEqual(report['summary']['legacy']['failed_cases'],1)
        self.assertEqual(report['summary']['bm25']['unstable_cases'],1)
        self.assertNotIn('SECRET',json.dumps(report))
        with self.assertRaises(EvaluationError):
            evaluate(cases,retrieve,k=26)

    def test_invalid_retrieval_identity(self):
        with self.assertRaises(EvaluationError):
            document_ranking(response(True)['results'], 1)


@override_settings(OPSHUB_RAG_BM25_ENABLED=False)
class EvaluationCommandTests(TestCase):
    def setUp(self):
        collection = KnowledgeCollection.objects.create(name='rag-evaluation-fixture')
        self.memory = KnowledgeDocument.objects.create(collection=collection,external_id='oom',
            title='OOM memory pressure',content='# Memory investigation\n\nReview memory pressure and OOM events.')
        self.deploy = KnowledgeDocument.objects.create(collection=collection,external_id='deploy',
            title='Release rollback',content='Rollback a failed deployment after checking release status.')
        self.ci = KnowledgeDocument.objects.create(collection=collection,external_id='ci',
            title='Jenkins build failure',content='Review compiler errors and failed build evidence.')
        self.metric = KnowledgeDocument.objects.create(collection=collection,external_id='metric',
            title='Prometheus latency saturation',content='Observe latency and saturation metrics.')
        self.persian = KnowledgeDocument.objects.create(collection=collection,external_id='fa',
            title='خطای حافظه',content='بررسی حافظه و کمبود حافظه سرویس')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'cases.json'

    def write(self,*cases):
        self.path.write_bytes(raw(*cases))

    def run_report(self,**kwargs):
        output = io.StringIO()
        call_command('evaluate_rag',str(self.path),stdout=output,**kwargs)
        return json.loads(output.getvalue())

    def test_actual_sql_comparison_and_default_no_vector(self):
        rows = [
            case('oom','OOM memory',[{'document_id':self.memory.pk,'grade':3}]),
            {**case('deploy','rollback release',[{'document_id':self.deploy.pk,'grade':3}]),'incident_family':'deployment_regression'},
            {**case('ci','Jenkins build failure',[{'document_id':self.ci.pk,'grade':3}]),'incident_family':'ci_failure'},
            {**case('metric','latency saturation',[{'document_id':self.metric.pk,'grade':3}]),'incident_family':'metric_anomaly'},
            case('persian','حافظه',[{'document_id':self.persian.pk,'grade':3}]),
            case('negative','quasar xylophone',[]),
        ]
        self.write(*rows)
        with patch('apps.knowledge.retrieval.get_chroma_collection') as chroma:
            report = self.run_report(k=3,repeats=2)
            chroma.assert_not_called()
        self.assertEqual(report['paired_cases'],6)
        self.assertEqual(report['paired_positive_cases'],5)
        for mode in ('legacy','bm25'):
            self.assertEqual(report['summary'][mode]['recall'],1)
            self.assertEqual(report['summary'][mode]['negative_abstention_rate'],1)
            self.assertEqual(report['summary'][mode]['latency_ms']['samples'],12)
        self.assertFalse(report['labeled_documents_changed'])
        self.assertEqual(KnowledgeDocument.objects.count(),5)

    def test_archived_labels_rejected_before_retrieval(self):
        self.write(case(labels=[{'document_id':self.memory.pk,'grade':3}]))
        self.memory.archived_at = timezone.now()
        self.memory.save(update_fields=['archived_at'])
        with patch('apps.knowledge.management.commands.evaluate_rag.retrieve_runbooks') as retrieve:
            with self.assertRaises(CommandError):
                self.run_report()
            retrieve.assert_not_called()

    def test_changed_labels_and_failed_runs_exit_nonzero_with_report(self):
        self.write(case(labels=[{'document_id':self.memory.pk,'grade':3}]))
        out = io.StringIO()
        def changed(*args,**kwargs):
            KnowledgeDocument.objects.filter(pk=self.memory.pk).update(index_status='failed')
            return response(self.memory.pk)
        with patch('apps.knowledge.management.commands.evaluate_rag.retrieve_runbooks',side_effect=changed):
            with self.assertRaises(CommandError):
                call_command('evaluate_rag',str(self.path),stdout=out)
        self.assertTrue(json.loads(out.getvalue())['labeled_documents_changed'])
        out = io.StringIO()
        with patch('apps.knowledge.management.commands.evaluate_rag.retrieve_runbooks',side_effect=RuntimeError('SECRET')):
            with self.assertRaises(CommandError):
                call_command('evaluate_rag',str(self.path),stdout=out)
        self.assertEqual(json.loads(out.getvalue())['summary']['bm25']['failed_cases'],1)
        self.assertNotIn('SECRET',out.getvalue())

    def test_hosted_rejected_and_vector_opt_in(self):
        self.write(case(labels=[{'document_id':self.memory.pk,'grade':3}]))
        with patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':'hosted'}):
            with self.assertRaises(CommandError):
                self.run_report()
        with patch('apps.knowledge.retrieval.get_chroma_collection',return_value=None) as chroma:
            result = self.run_report(k=1,include_vector=True)
            self.assertTrue(result['vector_requested'])
            self.assertEqual(chroma.call_count,2)
