import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def actor(*, nullable=False):
    return models.ForeignKey(to=settings.AUTH_USER_MODEL, on_delete=django.db.models.deletion.PROTECT,
        related_name='+', null=nullable, blank=nullable)


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0014_stop_resume_expiry'), ('mcp', '0003_systemsetting_revision'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(name='CompensationCase', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('snapshot', models.JSONField()), ('proposal', models.TextField()),
            ('revision', models.CharField(max_length=64)),
            ('state', models.CharField(default='proposed', max_length=20)),
            ('expires_at', models.DateTimeField()), ('report', models.TextField(blank=True)),
            ('review_note', models.TextField(blank=True)), ('created_at', models.DateTimeField(auto_now_add=True)),
            ('escalation', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name='compensation', to='dashboard.recoveryescalation')),
            ('requested_by', actor()), ('approved_by', actor(nullable=True)), ('reviewed_by', actor(nullable=True)),
        ], options={'permissions': [('review_compensationcase', 'Can review a manual compensation proposal'),
            ('verify_compensationcase', 'Can independently review compensation evidence')]}),
        migrations.CreateModel(name='ControlledConfigChange', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('snapshot', models.JSONField()), ('revision', models.CharField(max_length=64)),
            ('state', models.CharField(default='proposed', max_length=24)),
            ('expected_version', models.PositiveBigIntegerField()), ('epoch', models.UUIDField()),
            ('expires_at', models.DateTimeField()), ('created_at', models.DateTimeField(auto_now_add=True)),
            ('owner', actor()), ('approver', actor(nullable=True)),
            ('rollback_approver', actor(nullable=True)), ('verifier', actor(nullable=True)),
        ], options={'permissions': [('run_configrollback', 'Can propose and apply a bounded configuration change or restore'),
            ('review_configrollback', 'Can independently grant a configuration change or restore'),
            ('verify_configrollback', 'Can independently verify a configuration restore')]}),
    ]
