from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('knowledge', '0002_index_queue'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(
            name='PDFIngestionJob',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('filename', models.CharField(max_length=240)),
                ('title', models.CharField(blank=True, max_length=240)),
                ('source', models.CharField(blank=True, max_length=240)),
                ('payload', models.BinaryField(editable=False, null=True)),
                ('status', models.CharField(choices=[('queued', 'Queued'), ('running', 'Running'),
                    ('complete', 'Complete'), ('failed', 'Failed')], default='queued', max_length=12)),
                ('attempts', models.PositiveSmallIntegerField(default=0)),
                ('token', models.UUIDField(editable=False, null=True)),
                ('due_at', models.DateTimeField(blank=True, null=True)),
                ('error', models.CharField(blank=True, max_length=240)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('finished_at', models.DateTimeField(blank=True, null=True)),
                ('owner', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
                ('collection', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to='knowledge.knowledgecollection')),
                ('document', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to='knowledge.knowledgedocument')),
            ],
            options={'ordering': ['-created_at', '-pk'],
                'constraints': [models.UniqueConstraint(fields=('owner',), condition=models.Q(status__in=['queued', 'running']),
                    name='knowledge_one_active_pdf_per_owner')],
                'indexes': [models.Index(fields=['status', 'due_at'], name='knowledge_pdf_due_idx')]},
        ),
    ]
