import io
import uuid
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from .models import KnowledgeCollection, KnowledgeDocument
from .management.commands.prune_knowledge_vectors import stale_ids


class VectorPruneTests(TestCase):
    def test_only_provably_stale_ids_and_explicit_apply(self):
        collection = KnowledgeCollection.objects.create(name='maintenance')
        revision, old = uuid.uuid4(), uuid.uuid4()
        doc = KnowledgeDocument.objects.create(collection=collection, external_id='a',
            title='a', content='text', index_revision=revision, index_status='ready')
        current_id, stale_id = f'{doc.pk}:{revision}:0', f'{doc.pk}:{old}:0'
        batch = {'ids': [current_id, stale_id, 'unrelated'], 'metadatas': [
            {'document_id': str(doc.pk), 'index_revision': str(revision)},
            {'document_id': str(doc.pk), 'index_revision': str(old)}, {'document_id': str(doc.pk)}]}
        self.assertEqual(list(stale_ids(batch)), [stale_id])
        store = Mock()
        store.get.return_value = batch
        with patch('apps.knowledge.management.commands.prune_knowledge_vectors.get_chroma_collection', return_value=store):
            call_command('prune_knowledge_vectors', stdout=io.StringIO())
            store.delete.assert_not_called()
            with self.assertRaises(CommandError):
                call_command('prune_knowledge_vectors', apply=True)
            call_command('prune_knowledge_vectors', apply=True, confirm_offline=True, stdout=io.StringIO())
            store.delete.assert_called_once_with(ids=[stale_id])

    def test_collection_archive_is_not_treated_as_irreversible(self):
        collection = KnowledgeCollection.objects.create(name='archived', archived_at=timezone.now())
        doc = KnowledgeDocument.objects.create(collection=collection, external_id='a', title='a', content='text')
        self.assertEqual(list(stale_ids({'ids':[f'{doc.pk}:0'], 'metadatas':[{'document_id': str(doc.pk)}]})), [])
