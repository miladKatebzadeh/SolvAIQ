import io
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch, Mock

from django.core.management import call_command, CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from celery.exceptions import SoftTimeLimitExceeded

from apps.knowledge import reranker
from apps.knowledge.evaluation import evaluate, parse_dataset
from apps.knowledge.models import KnowledgeCollection, KnowledgeDocument
from apps.knowledge.retrieval import retrieve_runbooks


def candidate(pk, chunk=0):
    return {'document_id':pk,'chunk':chunk,'text':f'memory passage {pk}:{chunk}'}


class RankingTests(SimpleTestCase):
    def test_rank_and_stable_tie_without_mutating_input(self):
        rows = [candidate(i) for i in range(1,4)]
        with patch('apps.knowledge.reranker.predict', return_value=[.1,.9,.9]):
            result, meta = reranker.rerank('memory',rows,2)
        self.assertEqual([r['document_id'] for r in result],[2,3,1])
        self.assertEqual([r['rerank_rank'] for r in result],[1,2,3])
        self.assertEqual(meta['status'],'applied')
        self.assertNotIn('rerank_score', rows[0])

    def test_bounded_diverse_prefix_and_unmodified_tail(self):
        rows = [candidate(1,i) for i in range(10)] + [candidate(i) for i in range(2,100)]
        with patch('apps.knowledge.reranker.predict',side_effect=lambda q,p:[0]*len(p)) as predict:
            result, meta = reranker.rerank('memory',rows,3)
        self.assertEqual(meta['scored'],24)
        self.assertEqual(len(predict.call_args.args[1]),24)
        self.assertEqual(sum(r['document_id']==1 for r in result[:24]),2)
        self.assertEqual(result[24:32],rows[2:10])
        self.assertEqual(len(result),len(rows))

    def test_invalid_scores_and_timeout_preserve_original(self):
        rows=[candidate(1),candidate(2)]
        for scores in ([0], [True,1], [float('nan'),1], [[1],[2]], [1e7,2]):
            with patch('apps.knowledge.reranker.predict',return_value=scores):
                result, meta=reranker.rerank('memory',rows,2)
                self.assertIs(result,rows)
                self.assertEqual(meta['status'],'unavailable')
        with patch('apps.knowledge.reranker.predict',side_effect=subprocess.TimeoutExpired('worker',25)):
            self.assertIs(reranker.rerank('memory',rows,2)[0],rows)
        with patch('apps.knowledge.reranker.predict',side_effect=SoftTimeLimitExceeded):
            with self.assertRaises(SoftTimeLimitExceeded):
                reranker.rerank('memory',rows,2)
        self.assertFalse(reranker._LOCK.locked())

    def test_busy_empty_hosted_skip_prediction(self):
        rows=[candidate(1)]
        with patch('apps.knowledge.reranker.predict') as predict:
            self.assertEqual(reranker.rerank('memory',[],3)[1]['status'],'no_candidates')
            with reranker._LOCK:
                self.assertEqual(reranker.rerank('memory',rows,3)[1]['status'],'busy')
            with patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':'hosted'}):
                self.assertEqual(reranker.rerank('memory',rows,3)[1]['status'],'unavailable')
            predict.assert_not_called()

    def test_fixed_child_command_and_minimal_environment(self):
        with tempfile.TemporaryDirectory() as temp:
            Path(temp,'config.json').write_text('{}')
            with override_settings(OPSHUB_RAG_RERANK_MODEL_DIR=temp), patch.dict(os.environ,
                    {'DB_PASSWORD':'SECRET','HF_TOKEN':'SECRET','OPSHUB_WORKSPACE_ID':''}), patch(
                    'apps.knowledge.reranker.subprocess.run',return_value=Mock(stdout='[0.5]')) as run:
                self.assertEqual(reranker.predict('q'*3000,['p'*5000]),[.5])
            args=run.call_args
            self.assertEqual(args.args[0][1:3],['-m','apps.knowledge.reranker_worker'])
            self.assertEqual(args.kwargs['timeout'],25)
            self.assertNotIn('DB_PASSWORD',args.kwargs['env'])
            self.assertNotIn('HF_TOKEN',args.kwargs['env'])
            self.assertEqual(args.kwargs['env']['HF_HUB_OFFLINE'],'1')
            data=json.loads(args.kwargs['input'])
            self.assertEqual(len(data['query']),2048)
            self.assertEqual(len(data['passages'][0]),4096)

    def test_benchmark_pair_delta_and_fallback_failure(self):
        cases,_=parse_dataset(json.dumps({'version':1,'cases':[{'id':'q','query':'memory',
            'incident_family':None,'relevance':[{'document_id':42,'grade':3}]}]}).encode())
        calls=[]
        def retrieve(query,**kwargs):
            calls.append(kwargs)
            rerank=kwargs['rerank_enabled']
            return {'source':'postgres_fallback','results':[{'document_id':pk} for pk in
                ([42,99] if rerank else [99,42])],
                'reranking':{'status':'applied' if rerank else 'no_candidates'}}
        report=evaluate(cases,retrieve,k=2,indexed=True,rerank=True)
        self.assertEqual(report['cross_encoder_minus_bm25']['mrr'],.5)
        self.assertEqual(report['cross_encoder_paired_cases'],1)
        self.assertEqual([c['lexical_index'] for c in calls],[False,True,True])
        self.assertEqual([c['rerank_enabled'] for c in calls],[False,False,True])
        def failure(query,**kwargs):
            response=retrieve(query,**kwargs)
            response['reranking']['status']='unavailable'
            return response
        report=evaluate(cases,failure,k=2,rerank=True)
        self.assertEqual(report['summary']['cross_encoder']['failed_cases'],1)
        self.assertIsNone(report['cross_encoder_minus_bm25']['mrr'])


@override_settings(OPSHUB_RAG_RERANK_ENABLED=False,OPSHUB_RAG_BM25_ENABLED=True,
                   OPSHUB_RAG_LEXICAL_INDEX_ENABLED=False)
class RetrievalRerankTests(TestCase):
    def setUp(self):
        collection=KnowledgeCollection.objects.create(name='rerank-fixture')
        self.first=KnowledgeDocument.objects.create(collection=collection,external_id='first',
            title='Memory OOM',content='Memory pressure investigation.')
        self.second=KnowledgeDocument.objects.create(collection=collection,external_id='second',
            title='Memory advice',content='Memory symptoms and diagnosis.')
        KnowledgeDocument.objects.create(collection=collection,external_id='other',
            title='Deployment',content='Release rollback steps.')

    def test_real_sql_pipeline_opt_in_and_fallback(self):
        baseline=retrieve_runbooks('memory',use_vector=False,limit=2)
        with patch('apps.knowledge.reranker.predict',return_value=[0,1]) as predict:
            result=retrieve_runbooks('memory',use_vector=False,limit=2,rerank_enabled=True)
            predict.assert_called_once()
        ids=[r['document_id'] for r in baseline['results']]
        self.assertEqual([r['document_id'] for r in result['results']],ids[::-1])
        self.assertEqual(result['reranking']['status'],'applied')
        self.assertEqual(result['results'][0]['rerank_rank'],1)
        with patch('apps.knowledge.reranker.predict',side_effect=OSError):
            fallback=retrieve_runbooks('memory',use_vector=False,limit=2,rerank_enabled=True)
        self.assertEqual(fallback['results'],baseline['results'])
        self.assertEqual(fallback['reranking']['status'],'unavailable')
        with patch('apps.knowledge.reranker.predict') as predict:
            empty=retrieve_runbooks('quasar',use_vector=False,rerank_enabled=True)
            self.assertEqual(empty['reranking']['status'],'no_candidates')
            predict.assert_not_called()

    def test_command_rerank_and_baseline_do_not_follow_runtime_flag(self):
        with tempfile.TemporaryDirectory() as temp:
            Path(temp,'config.json').write_text('{}')
            path=Path(temp,'cases.json')
            path.write_text(json.dumps({'version':1,'cases':[{'id':'q','query':'memory',
                'incident_family':None,'relevance':[{'document_id':self.first.pk,'grade':3}]}]}))
            with override_settings(OPSHUB_RAG_RERANK_MODEL_DIR=temp,OPSHUB_RAG_RERANK_ENABLED=True), patch(
                    'apps.knowledge.reranker.predict',return_value=[.9,.1]) as predict:
                out=io.StringIO()
                call_command('evaluate_rag',str(path),k=2,rerank=True,stdout=out)
                self.assertEqual(json.loads(out.getvalue())['cross_encoder_paired_cases'],1)
                predict.assert_called_once()
                predict.reset_mock()
                call_command('evaluate_rag',str(path),k=2,stdout=io.StringIO())
                predict.assert_not_called()
            with override_settings(OPSHUB_RAG_RERANK_MODEL_DIR=''), self.assertRaises(CommandError):
                call_command('evaluate_rag',str(path),rerank=True,stdout=io.StringIO())
