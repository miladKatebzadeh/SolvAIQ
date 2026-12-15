from unittest.mock import patch

from django.test import SimpleTestCase

from apps.knowledge.chroma import index_document
from apps.knowledge.ingestion import (
    chunk_markdown,
    content_fingerprint,
    parse_front_matter,
)
from apps.knowledge.retrieval import _query_terms, _score_candidate


class FrontMatterTests(SimpleTestCase):
    def test_parses_runbook_metadata_and_removes_header_from_body(self):
        content = """---
id: release-deployment-failed-rollback
section: release
component: deploy
title: Deployment failed, decide and roll back
keywords: [deployment failed, rollback, release failed]
---

# Deployment failed

Rollback instructions.
"""
        metadata, body = parse_front_matter(content)

        self.assertEqual(metadata["id"], "release-deployment-failed-rollback")
        self.assertEqual(metadata["section"], "release")
        self.assertEqual(metadata["component"], "deploy")
        self.assertIn("rollback", metadata["keywords"])
        self.assertTrue(body.startswith("# Deployment failed"))
        self.assertNotIn("id: release-deployment-failed-rollback", body)

    def test_rejects_invalid_yaml_front_matter(self):
        with self.assertRaises(ValueError):
            parse_front_matter("---\nsection: [unterminated\n---\n# Runbook")

    def test_content_fingerprint_ignores_whitespace_only_changes(self):
        self.assertEqual(
            content_fingerprint("one\n two"),
            content_fingerprint("one   two"),
        )


class MarkdownChunkingTests(SimpleTestCase):
    def test_preserves_heading_context_and_fenced_code(self):
        fence = chr(96) * 3
        markdown = (
            "# Operations\n\n"
            "## Restart service\n\n"
            "Run the command below.\n\n"
            f"{fence}bash\n"
            "docker compose restart api\n"
            f"{fence}\n"
        )

        chunks = chunk_markdown(markdown, size=300)

        self.assertEqual(len(chunks), 1)
        self.assertIn("# Operations\n## Restart service", chunks[0])
        self.assertIn(f"{fence}bash\ndocker compose restart api\n{fence}", chunks[0])

    def test_splits_long_sections_without_cutting_words(self):
        paragraph = " ".join(f"operation{i}" for i in range(120))
        chunks = chunk_markdown(f"# Long section\n\n{paragraph}", size=180, overlap=20)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(chunk.startswith("# Long section") for chunk in chunks))
        self.assertTrue(all(not chunk.endswith("operation") for chunk in chunks))


class RetrievalRelevanceTests(SimpleTestCase):
    def test_rejects_deployment_rollback_runbook_for_exited_container(self):
        candidate = {
            "title": "Deployment failed, decide and roll back",
            "keywords": "deployment failed rollback release failed",
            "heading_path": "Release / Rollback",
            "section": "release",
            "component": "deploy",
            "text": (
                "Docker Compose pull the previous image tag and recreate "
                "the service after a failed release."
            ),
        }

        scored = _score_candidate(
            candidate,
            _query_terms("System Alert: Container grafana status exited"),
            "container_runtime",
        )

        self.assertIsNone(scored)

    def test_accepts_runbook_that_matches_container_exit_symptoms(self):
        candidate = {
            "title": "Container exited unexpectedly",
            "keywords": "container exited exit code oom",
            "heading_path": "Container runtime / Exit diagnosis",
            "section": "container_runtime",
            "component": "docker",
            "text": "Inspect the exit code and OOMKilled state for the container.",
        }

        scored = _score_candidate(
            candidate,
            _query_terms("System Alert: Container grafana status exited"),
            "container_runtime",
        )

        self.assertIsNotNone(scored)
        self.assertTrue(scored["family_match"])


class ChromaIndexingTests(SimpleTestCase):
    def test_stores_front_matter_as_scalar_chroma_metadata(self):
        class FakeCollection:
            def upsert(self, **kwargs):
                self.payload = kwargs

        collection = FakeCollection()
        content = """---
id: test-runbook
section: container_runtime
component: docker
title: Container exit diagnosis
keywords: [container exited, oom]
---

# Diagnose exit

Inspect the exit code.
"""
        with patch("apps.knowledge.chroma.delete_document_vectors"):
            count = index_document(
                collection,
                document_id=42,
                title="Container exit diagnosis",
                content=content,
                metadata={
                    "id": "test-runbook",
                    "section": "container_runtime",
                    "component": "docker",
                    "keywords": ["container exited", "oom"],
                },
                collection_id=3,
            )

        self.assertEqual(count, 1)
        metadata = collection.payload["metadatas"][0]
        self.assertEqual(metadata["document_id"], "42")
        self.assertEqual(metadata["section"], "container_runtime")
        self.assertEqual(metadata["component"], "docker")
        self.assertEqual(metadata["collection_id"], 3)
        self.assertIn("container exited", metadata["keywords"])
        self.assertIn("Title: Container exit diagnosis", collection.payload["documents"][0])


# Phase 8.5.1: candidate-pool BM25 and deterministic hybrid fusion.
from django.test import TestCase, override_settings
from apps.knowledge import bm25
from apps.knowledge.models import KnowledgeCollection, KnowledgeDocument
from apps.knowledge.retrieval import retrieve_runbooks


def rag_candidate(pk, text, *, chunk=0, distance=None, title='Runbook', **extra):
    return {'document_id': pk, 'chunk': chunk, 'text': text, 'title': title,
        'distance': distance, 'section': '', 'component': '', 'keywords': '',
        'heading_path': '', '_id': f'{pk}:{chunk}', **extra}


def rank(vector, lexical, query):
    return bm25.rank_candidates(vector, lexical, bm25.query_weights(query, (), {}),
        (), lambda row: False)


class BM25RankingTests(SimpleTestCase):
    def test_term_frequency_and_length_normalization(self):
        short = rag_candidate(1, 'oom oom memory')
        long = rag_candidate(2, 'oom oom ' + 'unrelated ' * 100)
        single = rag_candidate(3, 'oom memory memory')
        ranked = rank([], [single, long, short], 'oom')
        self.assertEqual(ranked[0]['document_id'], 1)
        self.assertGreater(ranked[0]['lexical_score'], ranked[1]['lexical_score'])
        self.assertEqual(ranked[0]['lexical_rank'], 1)

    def test_rare_term_receives_more_weight_than_common_term(self):
        rows = [rag_candidate(1, 'timeout detail'), rag_candidate(2, 'oom detail'),
            rag_candidate(3, 'timeout detail'), rag_candidate(4, 'timeout detail')]
        result = rank([], rows, 'oom timeout')
        self.assertEqual(result[0]['document_id'], 2)

    def test_canonical_dedup_independent_ranks_and_sql_precedence(self):
        vector = [rag_candidate(1, 'memory stale copy', chunk='0', distance=0.4),
            rag_candidate(1, 'memory other copy', distance=0.1),
            rag_candidate(2, 'irrelevant deployment', distance=0.01)]
        lexical = [rag_candidate(1, 'memory current SQL'), rag_candidate(3, 'memory advice')]
        result = rank(vector, lexical, 'memory')
        self.assertEqual(len(result), 2)
        row = result[0]
        self.assertEqual(row['document_id'], 1)
        self.assertEqual(row['text'], 'memory current SQL')
        self.assertEqual(row['retrieval_channels'], ['chroma', 'postgres'])
        self.assertEqual(row['distance'], 0.1)
        self.assertEqual(row['vector_rank'], 1)
        self.assertIsNone(result[1]['vector_rank'])

    def test_nonfinite_distance_and_deterministic_ties(self):
        rows = [rag_candidate(3, 'memory', distance=float('nan')),
            rag_candidate(1, 'memory', distance=float('inf'))]
        result = rank(rows, [], 'memory')
        self.assertEqual([r['document_id'] for r in result], [1,3])
        self.assertTrue(all(r['vector_rank'] is None for r in result))
        self.assertEqual(result, rank(list(reversed(rows)), [], 'memory'))

    def test_unicode_and_technical_tokens_and_bounds(self):
        self.assertEqual(bm25.tokenize('كاربرد يک خطا ۱۲۳'), ['کاربرد','یک','خطا','123'])
        self.assertIn('http-503', bm25.tokenize('HTTP-503'))
        self.assertIn('503', bm25.tokenize('HTTP-503'))
        weights = bm25.query_weights(' '.join('token'+str(i) for i in range(100)), (), {})
        self.assertEqual(len(weights), bm25.MAX_TERMS)
        self.assertEqual(rank([], [rag_candidate(1, 'memory' * 2000)], 'memory'), [])


@override_settings(OPSHUB_RAG_BM25_ENABLED=True)
class AdvancedRetrievalTests(TestCase):
    def setUp(self):
        self.collection = KnowledgeCollection.objects.create(name='rag-active')

    def doc(self, external_id, title, content, **extra):
        return KnowledgeDocument.objects.create(collection=self.collection,
            external_id=external_id, title=title, content=content, **extra)

    def test_sql_only_when_chroma_down_and_archived_documents_excluded(self):
        from django.utils import timezone
        relevant = self.doc('memory', 'OOM memory', '# Diagnose\n\nCheck memory pressure and OOM events.')
        self.doc('old', 'OOM memory', 'Check memory pressure.', archived_at=timezone.now())
        self.doc('irrelevant', 'Deployment', 'Rollback release.')
        with patch('apps.knowledge.retrieval.get_chroma_collection', side_effect=ConnectionError):
            result = retrieve_runbooks('OOM memory')
        self.assertEqual(result['source'], 'postgres_fallback')
        self.assertEqual(result['ranking']['algorithm'], 'bm25_rrf_v1')
        self.assertEqual({r['document_id'] for r in result['results']}, {relevant.pk})
        self.assertEqual(result['results'][0]['retrieval_channels'], ['postgres'])
        self.collection.archived_at = timezone.now()
        self.collection.save(update_fields=['archived_at'])
        with patch('apps.knowledge.retrieval.get_chroma_collection', return_value=None):
            self.assertEqual(retrieve_runbooks('OOM memory')['results'], [])

    def test_revision_gate_before_fusion_and_duplicate_channel(self):
        import uuid
        rev = uuid.uuid4()
        doc = self.doc('indexed','Memory failure','Memory pressure investigation.',
            index_revision=rev, index_status='ready')
        stale = rag_candidate(doc.pk, 'memory stale', distance=0.01, index_revision=str(uuid.uuid4()))
        valid = rag_candidate(doc.pk, 'memory valid vector', distance=0.2, index_revision=str(rev))
        with patch('apps.knowledge.retrieval.get_chroma_collection', return_value=object()), patch(
                'apps.knowledge.retrieval._chroma_candidates', return_value=[stale, valid]):
            result = retrieve_runbooks('memory')
            self.assertEqual(result['source'], 'hybrid')
            self.assertEqual(len(result['results']),1)
            row = result['results'][0]
            self.assertEqual(row['distance'],0.2)
            self.assertIn('Memory pressure investigation.',row['text'])
            self.assertEqual(row['retrieval_channels'],['chroma','postgres'])
            KnowledgeDocument.objects.filter(pk=doc.pk).update(index_status='queued')
            result = retrieve_runbooks('memory')
            self.assertEqual(result['source'],'postgres_fallback')
            self.assertIsNone(result['results'][0]['distance'])

    def test_per_document_diversity_and_opt_out(self):
        doc = self.doc('many','Memory investigation','\n\n'.join(
            '# Section '+str(i)+'\n\nMemory pressure '+('diagnostic detail ' * 50) for i in range(8)))
        another = self.doc('another','Memory alert','Memory exhaustion symptoms.')
        with patch('apps.knowledge.retrieval.get_chroma_collection',return_value=None):
            result = retrieve_runbooks('memory',limit=10)
            self.assertLessEqual(sum(row['document_id']==doc.pk for row in result['results']),2)
            self.assertIn(another.pk,{row['document_id'] for row in result['results']})
            with override_settings(OPSHUB_RAG_BM25_ENABLED=False):
                self.assertNotIn('ranking',retrieve_runbooks('memory'))

    def test_bounded_sql_prefilter_prefers_more_relevant_title(self):
        from apps.knowledge.retrieval import _postgres_candidates
        preferred = self.doc('preferred','Memory OOM','Memory OOM diagnosis.')
        for i in range(4):
            self.doc('distractor'+str(i),'Other title','Memory advice.')
        result = _postgres_candidates('memory oom',limit=1,advanced=True)
        self.assertEqual({r['document_id'] for r in result},{preferred.pk})
