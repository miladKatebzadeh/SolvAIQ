import uuid
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0010_remediation_preflight'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(name='RemediationDispatch', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('revision', models.CharField(max_length=64)),
            ('request_id', models.UUIDField(default=uuid.uuid4, unique=True, editable=False)),
            ('resource', models.CharField(max_length=255)),
            ('container_id', models.CharField(max_length=64)),
            ('created_at', models.DateTimeField(auto_now_add=True)),
            ('expires_at', models.DateTimeField()),
            ('claimed_at', models.DateTimeField(null=True, blank=True)),
            ('finished_at', models.DateTimeField(null=True, blank=True)),
            ('status', models.CharField(max_length=16, default='ready')),
            ('plan', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name='dispatch', to='dashboard.remediationplan')),
            ('preflight', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, to='dashboard.remediationpreflight')),
            ('reviewer', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
        ], options={
            'permissions': [('review_remediationdispatch', 'Can grant one live restart request'),
                ('run_remediationdispatch', 'Can dispatch one approved live restart request')],
            'constraints': [
                models.UniqueConstraint(fields=['resource'], condition=models.Q(claimed_at__isnull=False), name='dashboard_dispatch_resource_once'),
                models.UniqueConstraint(fields=['container_id'], condition=models.Q(claimed_at__isnull=False), name='dashboard_dispatch_container_once'),
            ],
        }),
    ]
