import hashlib
import uuid
from unittest.mock import patch

from django.test import TestCase, SimpleTestCase, override_settings
from django.utils import timezone

from apps.knowledge.ingestion import chunk_markdown
from apps.knowledge.contextual import augment, model_context, MAX_CONTEXT_CHARS
from apps.knowledge.models import KnowledgeCollection, KnowledgeDocument
from apps.knowledge.retrieval import retrieve_runbooks


def passage(word):
    return (word + ' ') * 85


def hit(doc, index, text, channels=('postgres',), revision=None):
    return {'document_id': doc.pk, 'chunk': index, 'text': text,
        'retrieval_channels': list(channels), '_context_revision': revision,
        'relevance_score': .01}


class ChunkIdentityTests(SimpleTestCase):
    def test_section_ids_do_not_change_existing_chunk_text(self):
        text = '# Repeated\n\n'+passage('first')+'\n\n'+passage('second')+'\n\n# Repeated\n\n'+passage('third')
        original = chunk_markdown(text)
        tagged = chunk_markdown(text, with_sections=True)
        self.assertEqual([chunk for _,chunk in tagged],original)
        self.assertGreater(len(set(section for section,_ in tagged)),1)


@override_settings(OPSHUB_RAG_BM25_ENABLED=True, OPSHUB_RAG_CONTEXTUAL_ENABLED=False,
    OPSHUB_RAG_QUERY_EXPANSION_ENABLED=False, OPSHUB_RAG_LEXICAL_INDEX_ENABLED=False,
    OPSHUB_RAG_RERANK_ENABLED=False)
class ContextTests(TestCase):
    def setUp(self):
        self.collection = KnowledgeCollection.objects.create(name='context-fixture')
        self.text = '# Memory\n\n'+passage('before')+'\n\n'+passage('oomanchor')+'\n\n'+passage('after')+'\n\n# Memory\n\n'+passage('separate')
        self.doc = KnowledgeDocument.objects.create(collection=self.collection,
            external_id='context',title='Operations',content=self.text)
        self.chunks = chunk_markdown(self.text)
        self.index = next(i for i,c in enumerate(self.chunks) if 'oomanchor' in c)

    def test_exact_anchor_neighbors_and_hashes(self):
        row = hit(self.doc,self.index,self.chunks[self.index])
        result, meta = augment([row])
        self.assertEqual(meta['status'],'applied')
        self.assertEqual(result[0]['text'],row['text'])
        self.assertEqual(result[0]['relevance_score'],row['relevance_score'])
        self.assertNotIn('context',row)
        context = result[0]['context']
        self.assertEqual(context['anchor_sha256'],hashlib.sha256(row['text'].encode()).hexdigest())
        for neighbor in context['neighbors']:
            self.assertEqual(neighbor['text'],self.chunks[neighbor['chunk']])
            self.assertEqual(neighbor['sha256'],hashlib.sha256(neighbor['text'].encode()).hexdigest())
            self.assertNotIn('separate',neighbor['text'])
        self.assertIn('ranked anchor',model_context(result))
        self.assertIn('reference only',model_context(result))

    def test_repeated_heading_boundary_and_no_duplicate_anchors(self):
        tagged = chunk_markdown(self.text,with_sections=True)
        end = max(i for i,(section,_) in enumerate(tagged) if section==0)
        result,meta=augment([hit(self.doc,end,self.chunks[end])])
        self.assertTrue(all(n['chunk'] != end+1 for n in result[0].get('context',{}).get('neighbors',[])))
        rows = [hit(self.doc,i,text) for i,text in enumerate(self.chunks)]
        result,meta=augment(rows)
        self.assertEqual(meta['anchors_enriched'],0)
        self.assertEqual(result,rows)

    def test_stale_anchor_and_revision_and_archive(self):
        row = hit(self.doc,self.index,self.chunks[self.index],('chroma',))
        revision = uuid.uuid4()
        KnowledgeDocument.objects.filter(pk=self.doc.pk).update(index_revision=revision,index_status='ready')
        result,meta=augment([row])
        self.assertEqual(meta['skipped']['revision_mismatch'],1)
        row['_context_revision']=str(revision)
        self.assertEqual(augment([row])[1]['status'],'applied')
        KnowledgeDocument.objects.filter(pk=self.doc.pk).update(content='different body')
        self.assertEqual(augment([row])[1]['skipped']['anchor_mismatch'],1)
        KnowledgeDocument.objects.filter(pk=self.doc.pk).update(archived_at=timezone.now())
        self.assertEqual(augment([row])[1]['skipped']['document_unavailable'],1)

    def test_budget_and_collection_visibility(self):
        docs = [self.doc]
        for i in range(10):
            docs.append(KnowledgeDocument.objects.create(collection=self.collection,
                external_id='doc'+str(i), title='Operations',content=self.text))
        result,meta=augment([hit(doc,self.index,self.chunks[self.index]) for doc in docs])
        self.assertLessEqual(meta['context_chars'],MAX_CONTEXT_CHARS)
        self.assertGreater(meta['skipped'].get('budget',0),0)
        self.collection.archived_at=timezone.now()
        self.collection.save(update_fields=['archived_at'])
        self.assertEqual(augment([hit(self.doc,self.index,self.chunks[self.index])])[1]['anchors_enriched'],0)

    def test_actual_retrieval_preserves_rank_and_anchor(self):
        baseline=retrieve_runbooks('oomanchor',use_vector=False,limit=1)
        self.assertEqual(len(baseline['results']),1)
        result=retrieve_runbooks('oomanchor',use_vector=False,limit=1,contextual_enabled=True)
        self.assertEqual(result['contextual_retrieval']['status'],'applied')
        self.assertEqual({k:v for k,v in result['results'][0].items() if k!='context'},baseline['results'][0])
        self.assertNotIn('_context_revision',result['results'][0])
        self.assertNotIn('contextual_retrieval',baseline)
        with override_settings(OPSHUB_RAG_CONTEXTUAL_ENABLED=True):
            self.assertNotIn('contextual_retrieval',retrieve_runbooks('oomanchor',use_vector=False,contextual_enabled=False))
