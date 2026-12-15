import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0008_ai_rating'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(
            name='RemediationRehearsal',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('plan_digest', models.CharField(max_length=64)),
                ('target', models.JSONField()),
                ('revision', models.CharField(max_length=64)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('expires_at', models.DateTimeField()),
                ('simulated_at', models.DateTimeField(blank=True, null=True)),
                ('result', models.JSONField(blank=True, default=dict)),
                ('approval', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, to='dashboard.planevent')),
                ('plan', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name='rehearsal', to='dashboard.remediationplan')),
                ('reviewer', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
            ],
            options={'permissions': [
                ('review_remediationrehearsal', 'Can grant a remediation simulation'),
                ('run_remediationrehearsal', 'Can consume a remediation simulation grant'),
            ]},
        ),
    ]
