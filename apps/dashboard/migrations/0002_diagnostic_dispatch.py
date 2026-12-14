from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0001_initial')]
    operations = [
        migrations.AddField(model_name='diagnosticjob', name='attempts',
            field=models.PositiveSmallIntegerField(default=0)),
        migrations.AddField(model_name='diagnosticjob', name='dispatch_after',
            field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name='diagnosticjob', name='dispatch_token',
            field=models.UUIDField(blank=True, null=True, editable=False)),
        migrations.AddField(model_name='diagnosticjob', name='lease_expires_at',
            field=models.DateTimeField(blank=True, null=True)),
        migrations.AddIndex(model_name='diagnosticjob',
            index=models.Index(fields=['status', 'dispatch_after'], name='dashboard_diag_dispatch_idx')),
        migrations.AddIndex(model_name='diagnosticjob',
            index=models.Index(fields=['status', 'lease_expires_at'], name='dashboard_diag_lease_idx')),
    ]
