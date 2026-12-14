from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0005_workflow_policy')]
    operations = [
        migrations.CreateModel(name='IsolatedRun', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('status', models.CharField(default='ready', max_length=16)),
            ('started_at', models.DateTimeField(blank=True, null=True)),
            ('finished_at', models.DateTimeField(blank=True, null=True)),
            ('results', models.JSONField(blank=True, default=list)),
            ('approval', models.OneToOneField(on_delete=models.PROTECT, to='dashboard.planevent')),
            ('plan', models.OneToOneField(on_delete=models.PROTECT, related_name='isolated_run',
                to='dashboard.remediationplan')),
        ]),
    ]
