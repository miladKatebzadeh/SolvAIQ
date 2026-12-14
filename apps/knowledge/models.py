from django.db import models
from django.conf import settings

class KnowledgeCollection(models.Model):
    name = models.SlugField(max_length=160, unique=True)
    description = models.TextField(blank=True)
    provider = models.CharField(max_length=40, default='chromadb')
    archived_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

class KnowledgeDocument(models.Model):
    collection = models.ForeignKey(KnowledgeCollection, related_name='documents', on_delete=models.CASCADE)
    external_id = models.CharField(max_length=180)
    title = models.CharField(max_length=240)
    content = models.TextField()
    metadata = models.JSONField(default=dict, blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Revision-specific vectors allow old or delayed writes to be ignored.
    index_revision = models.UUIDField(null=True, blank=True, editable=False)
    index_status = models.CharField(max_length=12, choices=[
        ('legacy', 'Legacy'), ('queued', 'Queued'), ('running', 'Running'),
        ('ready', 'Ready'), ('failed', 'Failed'), ('archived', 'Archived'),
    ], default='legacy')
    index_attempts = models.PositiveSmallIntegerField(default=0)
    index_due_at = models.DateTimeField(null=True, blank=True)
    index_token = models.UUIDField(null=True, blank=True, editable=False)
    index_chunks = models.PositiveIntegerField(default=0)

    class Meta:
        indexes = [models.Index(fields=['index_status', 'index_due_at'], name='knowledge_index_due_idx')]
        constraints = [models.UniqueConstraint(fields=['collection','external_id'], name='unique_collection_document')]


class PDFIngestionJob(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    collection = models.ForeignKey(KnowledgeCollection, on_delete=models.PROTECT, null=True, blank=True)
    document = models.ForeignKey(KnowledgeDocument, on_delete=models.SET_NULL, null=True, blank=True)
    filename = models.CharField(max_length=240)
    title = models.CharField(max_length=240, blank=True)
    source = models.CharField(max_length=240, blank=True)
    payload = models.BinaryField(null=True, editable=False)
    status = models.CharField(max_length=12, default='queued', choices=[
        ('queued', 'Queued'), ('running', 'Running'), ('complete', 'Complete'), ('failed', 'Failed')])
    attempts = models.PositiveSmallIntegerField(default=0)
    token = models.UUIDField(null=True, editable=False)
    due_at = models.DateTimeField(null=True, blank=True)
    error = models.CharField(max_length=240, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['owner'],
            condition=models.Q(status__in=['queued', 'running']), name='knowledge_one_active_pdf_per_owner')]
        indexes = [models.Index(fields=['status', 'due_at'], name='knowledge_pdf_due_idx')]
