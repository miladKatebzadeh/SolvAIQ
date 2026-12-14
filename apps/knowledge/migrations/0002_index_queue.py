from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('knowledge', '0001_initial')]
    operations = [
        migrations.AddField(model_name='knowledgedocument', name='index_revision',
            field=models.UUIDField(blank=True, editable=False, null=True)),
        migrations.AddField(model_name='knowledgedocument', name='index_status',
            field=models.CharField(choices=[('legacy', 'Legacy'), ('queued', 'Queued'), ('running', 'Running'),
                ('ready', 'Ready'), ('failed', 'Failed'), ('archived', 'Archived')], default='legacy', max_length=12)),
        migrations.AddField(model_name='knowledgedocument', name='index_attempts', field=models.PositiveSmallIntegerField(default=0)),
        migrations.AddField(model_name='knowledgedocument', name='index_due_at', field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name='knowledgedocument', name='index_token', field=models.UUIDField(blank=True, editable=False, null=True)),
        migrations.AddField(model_name='knowledgedocument', name='index_chunks', field=models.PositiveIntegerField(default=0)),
        migrations.AddIndex(model_name='knowledgedocument',
            index=models.Index(fields=['index_status', 'index_due_at'], name='knowledge_index_due_idx')),
    ]
