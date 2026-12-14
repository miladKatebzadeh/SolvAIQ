import io
import os
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import KnowledgeCollection, KnowledgeDocument, PDFIngestionJob
from .pdf_jobs import dispatch_pdf, enqueue, extract_pdf, ingest_pdf, recover


def sample_pdf():
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    font = DictionaryObject({NameObject('/Type'): NameObject('/Font'),
        NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
    page[NameObject('/Resources')] = DictionaryObject({
        NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
    stream = DecodedStreamObject()
    stream.set_data(b'BT /F1 12 Tf 10 100 Td (Check Redis service.) Tj ET')
    page[NameObject('/Contents')] = writer._add_object(stream)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@override_settings(OPSHUB_DJANGO_UI_ENABLED=True, OPSHUB_KNOWLEDGE_BACKEND='celery', OPSHUB_PDF_ASYNC=True)
class PDFQueueTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': '', 'OPSHUB_API_KEY': ''})
        env.start()
        self.addCleanup(env.stop)
        self.user = get_user_model().objects.create_user('pdf-user', is_staff=True)
        self.user.user_permissions.add(*Permission.objects.filter(content_type__app_label='knowledge',
            codename__in=['add_knowledgedocument', 'change_knowledgedocument']))
        self.client.force_login(self.user)
        self.collection = KnowledgeCollection.objects.create(name='pdf-runbooks')

    def create(self):
        return enqueue(self.user, SimpleUploadedFile('runbook.pdf', sample_pdf()), collection=self.collection)

    def reserve(self, job):
        with patch('apps.knowledge.pdf_jobs.ingest_pdf.apply_async') as publish:
            dispatch_pdf.run()
            publish.assert_called_once()
            self.assertEqual(publish.call_args.kwargs['args'][0], job.pk)
            self.assertEqual(len(publish.call_args.kwargs['args']), 2)
        job.refresh_from_db()
        return str(job.token)

    def test_real_pdf_extraction_and_atomic_ingestion(self):
        self.assertIn('Check Redis service.', extract_pdf(sample_pdf()))
        job = self.create()
        token = self.reserve(job)
        with patch('apps.knowledge.document_service.get_chroma_collection') as chroma:
            ingest_pdf.run(job.pk, token)
            ingest_pdf.run(job.pk, token)
            chroma.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, 'complete')
        self.assertIsNone(job.payload)
        self.assertEqual(job.document.index_status, 'queued')
        self.assertIn('Check Redis service.', job.document.content)
        self.assertEqual(KnowledgeDocument.objects.count(), 1)

    def test_submit_and_owner_only_status(self):
        result = self.client.post(reverse('dashboard:document_create'), {
            'collection': self.collection.pk, 'file': SimpleUploadedFile('runbook.pdf', sample_pdf())})
        self.assertEqual(result.status_code, 302)
        job = PDFIngestionJob.objects.get()
        self.assertRedirects(result, reverse('dashboard:pdf_job', args=[job.pk]))
        self.assertEqual(KnowledgeDocument.objects.count(), 0)
        other = get_user_model().objects.create_superuser('other-pdf', password='test-only-password')
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse('dashboard:pdf_job', args=[job.pk])).status_code, 404)

    def test_reject_bad_pdf_and_second_active_job(self):
        with self.assertRaises(ValidationError):
            enqueue(self.user, SimpleUploadedFile('bad.pdf', b'not pdf'))
        self.create()
        with self.assertRaises(ValidationError):
            self.create()

    def test_revoked_permissions_clear_payload(self):
        job = self.create()
        token = self.reserve(job)
        self.user.user_permissions.clear()
        with patch('apps.knowledge.pdf_jobs.extract_pdf') as parse:
            ingest_pdf.run(job.pk, token)
            parse.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')
        self.assertIsNone(job.payload)
        self.assertFalse(KnowledgeDocument.objects.exists())

    def test_invalid_pdf_fails_safely(self):
        job = enqueue(self.user, SimpleUploadedFile('bad.pdf', b'%PDF-invalid'))
        token = self.reserve(job)
        ingest_pdf.run(job.pk, token)
        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')
        self.assertIsNone(job.payload)
        self.assertFalse(KnowledgeDocument.objects.exists())

    def test_recovery_and_expired_token(self):
        job = self.create()
        token = self.reserve(job)
        PDFIngestionJob.objects.filter(pk=job.pk).update(status='running', attempts=1,
            due_at=timezone.now()-timedelta(seconds=1))
        recover(timezone.now())
        fresh = self.reserve(job)
        self.assertNotEqual(token, fresh)
        with patch('apps.knowledge.pdf_jobs.extract_pdf') as parse:
            ingest_pdf.run(job.pk, token)
            parse.assert_not_called()
        PDFIngestionJob.objects.filter(pk=job.pk).update(status='running', attempts=3,
            due_at=timezone.now()-timedelta(seconds=1))
        recover(timezone.now())
        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')
        self.assertIsNone(job.payload)

    def test_stale_worker_cannot_create_document(self):
        job = self.create()
        token = self.reserve(job)
        def expire(_):
            PDFIngestionJob.objects.filter(pk=job.pk).update(due_at=timezone.now()-timedelta(seconds=1))
            recover(timezone.now())
            return 'stale text'
        with patch('apps.knowledge.pdf_jobs.extract_pdf', side_effect=expire):
            ingest_pdf.run(job.pk, token)
        job.refresh_from_db()
        self.assertEqual(job.status, 'queued')
        self.assertFalse(KnowledgeDocument.objects.exists())
