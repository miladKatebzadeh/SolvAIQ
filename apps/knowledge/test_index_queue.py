import os
import uuid
from datetime import timedelta
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from .chroma import index_document
from .document_service import archive_document, ingest_document, update_document
from .models import KnowledgeCollection, KnowledgeDocument
from .retrieval import retrieve_runbooks
from .serializers import KnowledgeDocumentSerializer
from .tasks import dispatch_index, index_runbook, recover_expired


@override_settings(OPSHUB_KNOWLEDGE_BACKEND='celery')
class IndexQueueTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': ''})
        env.start()
        self.addCleanup(env.stop)
        self.collection = KnowledgeCollection.objects.create(name='test-runbooks')

    def create(self):
        with patch('apps.knowledge.document_service.get_chroma_collection') as chroma:
            doc, updated, count = ingest_document({'title': 'Docker memory failure',
                'content': 'Docker container memory failure check limits.'}, collection_id=self.collection.pk)
            chroma.assert_not_called()
        self.assertFalse(updated)
        self.assertEqual(count, 0)
        return doc

    def reserve(self, doc):
        with patch('apps.knowledge.tasks.index_runbook.apply_async') as publish:
            dispatch_index.run()
            publish.assert_called_once()
            self.assertEqual(publish.call_args.kwargs['args'][0], doc.pk)
        doc.refresh_from_db()
        return str(doc.index_token)

    def edit(self, doc):
        serializer = KnowledgeDocumentSerializer(doc, data={'content': 'Docker new memory recovery procedure.'}, partial=True)
        serializer.is_valid(raise_exception=True)
        return update_document(serializer)[0]

    def test_ingest_commits_queue_and_worker_indexes_once(self):
        doc = self.create()
        self.assertEqual(doc.index_status, 'queued')
        token = self.reserve(doc)
        with patch('apps.knowledge.tasks.get_chroma_collection', return_value=object()), patch(
            'apps.knowledge.tasks.index_document', return_value=2) as index:
            index_runbook.run(doc.pk, token)
            index_runbook.run(doc.pk, token)
            index.assert_called_once()
            self.assertEqual(index.call_args.kwargs['revision'], doc.index_revision)
        doc.refresh_from_db()
        self.assertEqual((doc.index_status, doc.index_chunks, doc.index_attempts), ('ready', 2, 1))

    def test_edit_invalidates_reserved_message(self):
        doc = self.create()
        old = self.reserve(doc)
        previous = doc.index_revision
        changed = self.edit(doc)
        self.assertNotEqual(previous, changed.index_revision)
        with patch('apps.knowledge.tasks.index_document') as index:
            index_runbook.run(doc.pk, old)
            index.assert_not_called()
        doc.refresh_from_db()
        self.assertEqual(doc.index_status, 'queued')

    def test_delayed_worker_cannot_mark_new_revision_ready(self):
        doc = self.create()
        token = self.reserve(doc)
        with patch('apps.knowledge.tasks.get_chroma_collection', return_value=object()), patch(
            'apps.knowledge.tasks.index_document', side_effect=lambda *a, **kw: (self.edit(doc), 2)[1]):
            index_runbook.run(doc.pk, token)
        doc.refresh_from_db()
        self.assertEqual(doc.index_status, 'queued')
        self.assertEqual(doc.index_chunks, 0)

    def test_archive_prevents_claim_and_preserves_sql(self):
        doc = self.create()
        token = self.reserve(doc)
        with patch('apps.knowledge.document_service.get_chroma_collection') as chroma:
            archive_document(doc)
            chroma.assert_not_called()
        with patch('apps.knowledge.tasks.index_document') as index:
            index_runbook.run(doc.pk, token)
            index.assert_not_called()
        doc.refresh_from_db()
        self.assertEqual(doc.index_status, 'archived')
        self.assertIsNotNone(doc.archived_at)

    def test_failed_publish_and_expired_execution_recovered(self):
        doc = self.create()
        with patch('apps.knowledge.tasks.index_runbook.apply_async', side_effect=ConnectionError):
            dispatch_index.run()
        doc.refresh_from_db()
        self.assertEqual(doc.index_status, 'queued')
        KnowledgeDocument.objects.filter(pk=doc.pk).update(index_due_at=timezone.now() - timedelta(seconds=1))
        token = self.reserve(doc)
        KnowledgeDocument.objects.filter(pk=doc.pk).update(index_status='running', index_attempts=1,
            index_due_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(recover_expired(timezone.now()), (1, 0))
        doc.refresh_from_db()
        self.assertEqual(doc.index_status, 'queued')
        self.assertIsNone(doc.index_token)
        self.assertNotEqual(token, str(doc.index_token))

    def test_retry_exhaustion_and_admin_requeue(self):
        doc = self.create()
        KnowledgeDocument.objects.filter(pk=doc.pk).update(index_attempts=2)
        token = self.reserve(doc)
        with patch('apps.knowledge.tasks.get_chroma_collection', return_value=None):
            index_runbook.run(doc.pk, token)
        doc.refresh_from_db()
        self.assertEqual(doc.index_status, 'failed')
        self.assertEqual(doc.index_attempts, 3)
        previous = doc.index_revision
        call_command('queue_knowledge_index', failed=True)
        doc.refresh_from_db()
        self.assertEqual(doc.index_status, 'queued')
        self.assertEqual(doc.index_attempts, 0)
        self.assertNotEqual(doc.index_revision, previous)

    def test_revision_qualified_vector_ids_do_not_delete_newer_vectors(self):
        store = Mock()
        rev = uuid.uuid4()
        index_document(store, 19, 'Runbook', 'Docker memory recovery steps.', revision=rev)
        store.delete.assert_not_called()
        self.assertTrue(store.upsert.call_args.kwargs['ids'][0].startswith(f'19:{rev}:'))
        self.assertEqual(store.upsert.call_args.kwargs['metadatas'][0]['index_revision'], str(rev))

    def test_retrieval_excludes_old_and_uncommitted_vectors(self):
        doc = self.create()
        candidate = {'text': 'Docker memory failure stale vector', 'title': 'Docker memory failure',
            'document_id': doc.pk, 'chunk': 0, 'section': 'container_runtime', 'component': 'docker',
            'keywords': 'docker memory', 'heading_path': '', 'distance': 0.05,
            'retrieval_source': 'chroma', '_id': 'old', 'index_revision': str(uuid.uuid4())}
        with patch('apps.knowledge.retrieval.get_chroma_collection', return_value=object()), patch(
            'apps.knowledge.retrieval._chroma_candidates', return_value=[candidate]), patch(
            'apps.knowledge.retrieval._postgres_candidates', return_value=[]):
            self.assertEqual(retrieve_runbooks('docker memory')['results'], [])
            candidate['index_revision'] = str(doc.index_revision)
            self.assertEqual(retrieve_runbooks('docker memory')['results'], [])
            KnowledgeDocument.objects.filter(pk=doc.pk).update(index_status='ready')
            self.assertTrue(retrieve_runbooks('docker memory')['results'])

    @override_settings(OPSHUB_KNOWLEDGE_BACKEND='local')
    def test_local_mode_no_dispatch(self):
        with patch('apps.knowledge.tasks.index_runbook.apply_async') as publish:
            dispatch_index.run()
            publish.assert_not_called()
