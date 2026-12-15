import io
import json
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch
from unittest import skipUnless

from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from apps.knowledge import bm25
from apps.knowledge.query_expansion import expand, MAX_ADDED, ALIAS_WEIGHT
from apps.knowledge.evaluation import evaluate, parse_dataset
from apps.knowledge.models import KnowledgeCollection, KnowledgeDocument
from apps.knowledge.retrieval import retrieve_runbooks, _STOPWORDS, _SYNONYMS


def expansion(query):
    weights = bm25.query_weights(query, _STOPWORDS, _SYNONYMS)
    return expand(query, weights, _STOPWORDS)


class ExpansionTests(SimpleTestCase):
    def test_persian_normalization_and_original_weights(self):
        query = 'كمبود حافظه'
        original = bm25.query_weights(query, _STOPWORDS, _SYNONYMS)
        result = expansion(query)
        self.assertEqual(result.status, 'applied')
        self.assertIn('oom', result.added)
        self.assertIn('memory', result.added)
        self.assertTrue(all(result.weights[k] == v for k, v in original.items()))
        self.assertTrue(all(result.weights[k] == ALIAS_WEIGHT for k in result.added))

    def test_exact_phrase_and_negation(self):
        self.assertEqual(expansion('loom').status, 'unchanged')
        self.assertEqual(expansion('ordinary memory').status, 'unchanged')
        for query in ('no OOM', 'not HTTP-503', 'بدون کمبود حافظه'):
            self.assertEqual(expansion(query).status, 'skipped')
            self.assertIsNone(expansion(query).variant)
        self.assertIn('gateway', expansion('خطای ۵۰۴').added)
        self.assertIn('crashloopbackoff', expansion('restart loop').added)

    def test_bounded_and_deterministic(self):
        query = 'OOM crashloopbackoff disk full imagepullbackoff connection refused HTTP-504 HTTP-503 build failure'
        first = expansion(query)
        self.assertEqual(first, expansion(query))
        self.assertLessEqual(len(first.added), MAX_ADDED)
        self.assertLessEqual(len(first.weights), bm25.MAX_TERMS*2)
        self.assertNotIn('SECRET', expansion('OOM SECRET arbitrary instructions').variant)
        self.assertEqual(expansion('OOM '+('x '*5000)).metadata()['variant_count'], 1)

    def test_evaluation_paired_and_explicit_modes(self):
        raw = json.dumps({'version':1,'cases':[{'id':'q','query':'کمبود حافظه',
            'incident_family':None,'relevance':[{'document_id':42,'grade':3}]}]}).encode()
        cases,_ = parse_dataset(raw)
        calls=[]
        def retrieve(query, **kwargs):
            calls.append(kwargs)
            enabled=kwargs['expansion_enabled']
            result={'source':'postgres_fallback','results':[{'document_id':42 if enabled else 99}]}
            if enabled:
                result['query_expansion']={'status':'applied'}
            return result
        report=evaluate(cases,retrieve,k=1,indexed=True,expand=True)
        self.assertEqual(report['expanded_minus_bm25']['recall'],1)
        self.assertEqual(report['expanded_paired_cases'],1)
        self.assertEqual([c['expansion_enabled'] for c in calls],[False,False,True])
        self.assertEqual([c['lexical_index'] for c in calls],[False,True,True])
        self.assertTrue(all(not c['rerank_enabled'] for c in calls))
        def bad(query,**kwargs):
            result=retrieve(query,**kwargs)
            result.pop('query_expansion',None)
            return result
        self.assertEqual(evaluate(cases,bad,k=1,expand=True)['summary']['expanded']['failed_cases'],1)


@override_settings(OPSHUB_RAG_BM25_ENABLED=True, OPSHUB_RAG_QUERY_EXPANSION_ENABLED=False,
                   OPSHUB_RAG_LEXICAL_INDEX_ENABLED=False, OPSHUB_RAG_RERANK_ENABLED=False)
class ExpansionRetrievalTests(TestCase):
    def setUp(self):
        self.collection=KnowledgeCollection.objects.create(name='expansion-fixture')
        self.doc=KnowledgeDocument.objects.create(collection=self.collection,external_id='oom',
            title='OOM diagnosis',content='Inspect memory pressure and oomkilled containers.')
        KnowledgeDocument.objects.create(collection=self.collection,external_id='archived',
            title='OOM archived',content='OOM memory pressure',archived_at=timezone.now())
        KnowledgeDocument.objects.create(collection=self.collection,external_id='other',
            title='Release',content='Deployment rollout and rollback.')

    def test_actual_sql_cross_language_and_flag(self):
        base=retrieve_runbooks('کمبود حافظه',use_vector=False)
        self.assertEqual(base['results'],[])
        result=retrieve_runbooks('کمبود حافظه',use_vector=False,expansion_enabled=True)
        self.assertEqual([r['document_id'] for r in result['results']],[self.doc.pk])
        self.assertEqual(result['query_expansion']['status'],'applied')
        self.assertNotIn('query_expansion',base)
        with override_settings(OPSHUB_RAG_QUERY_EXPANSION_ENABLED=True):
            self.assertEqual(retrieve_runbooks('کمبود حافظه',use_vector=False)['results'],result['results'])
            self.assertEqual(retrieve_runbooks('کمبود حافظه',use_vector=False,expansion_enabled=False)['results'],[])

    @skipUnless(connection.vendor=='postgresql','Native GIN required')
    def test_indexed_cross_language(self):
        result=retrieve_runbooks('کمبود حافظه',use_vector=False,lexical_index=True,expansion_enabled=True)
        self.assertEqual([r['document_id'] for r in result['results']],[self.doc.pk])
        self.assertEqual(result['ranking']['lexical_candidate_backend'],'postgres_fts_gin_v1')

    def test_vector_extra_revision_gate_distance_and_dedup(self):
        rev=uuid.uuid4()
        KnowledgeDocument.objects.filter(pk=self.doc.pk).update(index_revision=rev,index_status='ready')
        other=KnowledgeDocument.objects.create(collection=self.collection,external_id='extra',
            title='Other title',content='unrelated SQL text',index_revision=rev,index_status='ready')
        def row(doc, revision, distance):
            return {'document_id':doc.pk,'chunk':0,'text':'OOM memory pressure',
                'title':'OOM','keywords':'','heading_path':'','section':'','component':'',
                'distance':distance,'index_revision':str(revision),'_id':f'{doc.pk}:0'}
        with patch('apps.knowledge.retrieval.get_chroma_collection',return_value=object()), patch(
                'apps.knowledge.retrieval._chroma_candidates',side_effect=[
                    [row(self.doc,rev,.4)], [row(self.doc,rev,.01),row(other,rev,.02),
                    row(other,uuid.uuid4(),.001)]]) as query:
            result=retrieve_runbooks('کمبود حافظه',limit=3,expansion_enabled=True)
        self.assertEqual(query.call_count,2)
        self.assertEqual(query.call_args_list[0].args[1],'کمبود حافظه')
        self.assertIn('oom',query.call_args_list[1].args[1])
        rows={r['document_id']:r for r in result['results']}
        self.assertEqual(len(result['results']),2)
        self.assertEqual(rows[self.doc.pk]['distance'],.4)
        self.assertIsNone(rows[other.pk]['distance'])
        self.assertIsNone(rows[other.pk]['vector_rank'])
        # No alias-only stale vector may survive the revision gate.
        KnowledgeDocument.objects.filter(pk=other.pk).update(index_status='queued')
        with patch('apps.knowledge.retrieval.get_chroma_collection',return_value=object()), patch(
                'apps.knowledge.retrieval._chroma_candidates',side_effect=[[],[row(other,rev,.02)]]):
            result=retrieve_runbooks('کمبود حافظه',expansion_enabled=True)
        self.assertNotIn(other.pk,{r['document_id'] for r in result['results']})

    def test_command_with_real_sql_and_baseline_override(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'cases.json'
            path.write_text(json.dumps({'version':1,'cases':[{'id':'q','query':'کمبود حافظه',
                'incident_family':None,'relevance':[{'document_id':self.doc.pk,'grade':3}]}]}))
            with override_settings(OPSHUB_RAG_QUERY_EXPANSION_ENABLED=True):
                out=io.StringIO()
                call_command('evaluate_rag',str(path),expand=True,k=1,stdout=out)
            report=json.loads(out.getvalue())
            self.assertEqual(report['expanded_minus_bm25']['recall'],1)
            self.assertEqual(report['summary']['bm25']['recall'],0)
            self.assertEqual(report['summary']['expanded']['recall'],1)
            self.assertNotIn('کمبود',out.getvalue())
