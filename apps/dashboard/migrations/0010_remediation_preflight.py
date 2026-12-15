import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0009_remediation_rehearsal')]
    operations = [
        migrations.CreateModel(
            name='RemediationPreflight',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('revision', models.CharField(max_length=64)),
                ('status', models.CharField(max_length=16, default='started')),
                ('started_at', models.DateTimeField()),
                ('finished_at', models.DateTimeField(blank=True, null=True)),
                ('expires_at', models.DateTimeField()),
                ('observation', models.JSONField(blank=True, default=dict)),
                ('rehearsal', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name='preflight', to='dashboard.remediationrehearsal')),
            ],
            options={'permissions': [('run_remediationpreflight', 'Can request one live read-only target observation')]},
        ),
    ]
