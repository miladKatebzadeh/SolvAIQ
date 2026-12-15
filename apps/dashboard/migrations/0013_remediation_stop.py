import uuid
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def initialize(apps, schema_editor):
    apps.get_model('dashboard', 'RemediationStopControl').objects.using(
        schema_editor.connection.alias).create(pk=1, stopped=True)
    apps.get_model('dashboard', 'RemediationDispatch').objects.using(
        schema_editor.connection.alias).filter(status='ready', claimed_at__isnull=True).update(status='revoked')


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0012_recovery_escalation'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(name='RemediationStopControl', fields=[
            ('id', models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
            ('stopped', models.BooleanField(default=True)),
            ('epoch', models.UUIDField(default=uuid.uuid4, editable=False)),
            ('resume_requested_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                related_name='+', to=settings.AUTH_USER_MODEL)),
        ], options={
            'constraints': [models.CheckConstraint(condition=models.Q(id=1), name='dashboard_stop_singleton')],
            'permissions': [('stop_remediation', 'Can stop secure remediation and request resumption'),
                ('resume_remediation', 'Can independently approve secure remediation resumption')],
        }),
        migrations.RunPython(initialize, migrations.RunPython.noop),
    ]
