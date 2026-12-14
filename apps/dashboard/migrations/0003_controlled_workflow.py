from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('dashboard', '0002_diagnostic_dispatch'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name='RemediationPlan',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('state', models.CharField(choices=[('proposed', 'Awaiting review'),
                    ('approved', 'Approved for manual work'), ('rejected', 'Rejected'),
                    ('expired', 'Expired'), ('cancelled', 'Cancelled'),
                    ('invalidated', 'Invalidated by changed evidence'), ('manual', 'Manual work in progress'),
                    ('verify', 'Awaiting independent verification'), ('verification_passed', 'Human verification passed'),
                    ('verification_failed', 'Human verification failed')], default='proposed', max_length=24)),
                ('scope', models.JSONField()),
                ('report_snapshot', models.JSONField()),
                ('steps', models.TextField()),
                ('rollback', models.TextField()),
                ('verification', models.TextField()),
                ('digest', models.CharField(max_length=64)),
                ('expires_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('job', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,
                    related_name='remediation_plan', to='dashboard.diagnosticjob')),
                ('incident', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='incidents.incident')),
                ('owner', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                    related_name='remediation_plans', to=settings.AUTH_USER_MODEL)),
            ],
            options={'ordering': ['-created_at', '-pk'],
                'indexes': [models.Index(fields=['state', 'expires_at'], name='dashboard_plan_expiry_idx')],
                'permissions': [('review_remediationplan', 'Can approve or reject remediation plans'),
                    ('verify_remediationplan', 'Can independently verify manual remediation')],
                'constraints': [models.UniqueConstraint(fields=('incident',),
                    condition=models.Q(state__in=['proposed', 'approved', 'manual', 'verify']),
                    name='dashboard_one_active_plan_per_incident')]},
        ),
        migrations.CreateModel(
            name='PlanEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('actor', models.CharField(max_length=160)),
                ('actor_id_snapshot', models.CharField(blank=True, max_length=64)),
                ('from_state', models.CharField(blank=True, max_length=24)),
                ('to_state', models.CharField(max_length=24)),
                ('note', models.TextField(blank=True)),
                ('digest', models.CharField(max_length=64)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('plan', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                    related_name='events', to='dashboard.remediationplan')),
            ],
            options={'ordering': ['created_at', 'pk']},
        ),
    ]
