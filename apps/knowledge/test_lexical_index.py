import io
import json
import tempfile
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.knowledge.lexical_index import candidates, eligible, index_ready, vector, INDEX_NAME, MAX_DOCUMENT_BYTES
from apps.knowledge.models import KnowledgeCollection, KnowledgeDocument
from apps.knowledge.retrieval import retrieve_runbooks


class LexicalBackendTests(TestCase):
    @skipUnless(connection.vendor != 'postgresql', 'SQLite compatibility')
    def test_sqlite_default_and_explicit_indexed_rejection(self):
        c = KnowledgeCollection.objects.create(name='sqlite-fts')
        doc = KnowledgeDocument.objects.create(collection=c, external_id='memory',
            title='Memory OOM', content='Memory pressure investigation.')
        self.assertFalse(index_ready())
        with override_settings(OPSHUB_RAG_LEXICAL_INDEX_ENABLED=False):
            result = retrieve_runbooks('memory', advanced=True, use_vector=False)
            self.assertEqual(result['results'][0]['document_id'],doc.pk)
            self.assertEqual(result['ranking']['lexical_candidate_backend'],'substring')
        with self.assertRaises(ValueError):
            retrieve_runbooks('memory',advanced=True,use_vector=False,lexical_index=True)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'cases.json'
            path.write_text(json.dumps({'version':1,'cases':[{'id':'q','query':'memory',
                'incident_family':None,'relevance':[{'document_id':doc.pk,'grade':3}]}]}))
            with self.assertRaises(CommandError):
                call_command('evaluate_rag',str(path),indexed=True,stdout=io.StringIO())


@skipUnless(connection.vendor == 'postgresql', 'Requires native PostgreSQL GIN')
class PostgresLexicalTests(TestCase):
    def setUp(self):
        self.collection = KnowledgeCollection.objects.create(name='fts-active')

    def doc(self,key,title,content,**extra):
        return KnowledgeDocument.objects.create(collection=self.collection,external_id=key,
            title=title,content=content,**extra)

    def ids(self,term):
        return [row.pk for row in candidates({term:1.0})]

    def test_index_exists_and_is_planner_eligible(self):
        self.assertTrue(index_ready())
        self.doc('one','Memory OOM','Memory exhaustion.')
        with connection.cursor() as cursor:
            cursor.execute('SET LOCAL enable_seqscan=off')
            cursor.execute(f"""EXPLAIN (FORMAT JSON) SELECT id FROM knowledge_knowledgedocument
                WHERE {eligible()} AND {vector()} @@ plainto_tsquery('pg_catalog.simple'::regconfig,%s)""",['memory'])
            plan = cursor.fetchone()[0]
            cursor.execute('SET LOCAL enable_seqscan=on')
        self.assertIn(INDEX_NAME,str(plan))

    def test_language_and_identifier_normalization(self):
        doc = self.doc('fa','كاربرد يک سرویس','خطای حافظه ۵۰۳ HTTP-503')
        self.assertEqual(self.ids('کاربرد'),[doc.pk])
        self.assertEqual(self.ids('حافظه'),[doc.pk])
        self.assertEqual(self.ids('503'),[doc.pk])
        self.assertEqual(self.ids('http'),[doc.pk])
        self.assertEqual(self.ids('irrelevant'),[])
        result = retrieve_runbooks('کاربرد 503',advanced=True,use_vector=False,lexical_index=True)
        self.assertEqual(result['results'][0]['document_id'],doc.pk)
        self.assertEqual(result['ranking']['lexical_candidate_backend'],'postgres_fts_gin_v1')

    def test_transactional_update_rollback_archive_restore_and_delete(self):
        doc = self.doc('change','Operations','memory investigation')
        self.assertEqual(self.ids('memory'),[doc.pk])
        try:
            with transaction.atomic():
                KnowledgeDocument.objects.filter(pk=doc.pk).update(content='latency investigation')
                self.assertEqual(self.ids('memory'),[])
                self.assertEqual(self.ids('latency'),[doc.pk])
                raise RuntimeError('rollback')
        except RuntimeError:
            pass
        self.assertEqual(self.ids('memory'),[doc.pk])
        self.assertEqual(self.ids('latency'),[])
        KnowledgeDocument.objects.filter(pk=doc.pk).update(content='latency investigation')
        self.assertEqual(self.ids('memory'),[])
        self.assertEqual(self.ids('latency'),[doc.pk])
        KnowledgeDocument.objects.filter(pk=doc.pk).update(archived_at=timezone.now())
        self.assertEqual(self.ids('latency'),[])
        KnowledgeDocument.objects.filter(pk=doc.pk).update(archived_at=None)
        self.assertEqual(self.ids('latency'),[doc.pk])
        self.collection.archived_at=timezone.now()
        self.collection.save(update_fields=['archived_at'])
        self.assertEqual(self.ids('latency'),[])
        self.collection.archived_at=None
        self.collection.save(update_fields=['archived_at'])
        self.assertEqual(self.ids('latency'),[doc.pk])
        doc.delete()
        self.assertEqual(self.ids('latency'),[])

    def test_bounds_and_title_weight_and_determinism(self):
        best=self.doc('best','Memory','Memory pressure')
        other=self.doc('other','Generic','Memory pressure')
        self.doc('large','Memory','memory '+('x' * MAX_DOCUMENT_BYTES))
        self.doc('irrelevant','Release','Deploy release')
        ids=self.ids('memory')
        self.assertEqual(ids,[best.pk,other.pk])
        self.assertEqual(ids,self.ids('memory'))
        self.assertEqual([r.pk for r in candidates({'memory':1.0},limit=1)],[best.pk])
        self.assertEqual(self.ids("memory'); DROP TABLE knowledge_knowledgedocument; --"),[])
        self.assertEqual(KnowledgeDocument.objects.count(),4)

    def test_indexed_evaluation_uses_explicit_backend_and_no_vector(self):
        doc=self.doc('evaluate','Memory OOM','Memory OOM pressure.')
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'cases.json'
            path.write_text(json.dumps({'version':1,'cases':[{'id':'q','query':'memory',
                'incident_family':'container_runtime','relevance':[{'document_id':doc.pk,'grade':3}]}]}))
            out=io.StringIO()
            with patch('apps.knowledge.retrieval.get_chroma_collection') as chroma, patch(
                    'apps.knowledge.lexical_index.candidates', wraps=candidates) as fts:
                call_command('evaluate_rag',str(path),k=2,repeats=2,indexed=True,stdout=out)
                self.assertEqual(fts.call_count,2)
                chroma.assert_not_called()
            report=json.loads(out.getvalue())
            self.assertTrue(report['indexed_bm25_requested'])
            self.assertEqual(report['paired_cases'],1)
            self.assertEqual(report['summary']['bm25']['recall'],1)

    def test_old_matching_document_found_among_newer_unrelated_documents(self):
        old = self.doc('old', 'Memory OOM', 'Memory pressure investigation.')
        KnowledgeDocument.objects.bulk_create([
            KnowledgeDocument(collection=self.collection, external_id=f'noise-{i}',
                title='Deployment notes', content='Release status and rollout.')
            for i in range(100)
        ])
        self.assertEqual(self.ids('memory'), [old.pk])

    def test_shorter_existing_statement_timeout_is_restored(self):
        self.doc('timeout','Memory','Memory pressure')
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout='2s'")
        self.assertEqual(len(self.ids('memory')),1)
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('statement_timeout')")
            self.assertEqual(cursor.fetchone()[0],'2s')
            cursor.execute("SET LOCAL statement_timeout=0")
