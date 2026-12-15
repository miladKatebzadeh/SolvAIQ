import uuid
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def seed(apps, schema_editor):
    apps.get_model('dashboard', 'RemediationStop').objects.using(schema_editor.connection.alias).create(pk=1)


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0012_recovery_escalation'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(name='RemediationStop', fields=[
            ('id', models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False, serialize=False)),
            ('stopped', models.BooleanField(default=True)),
            ('epoch', models.UUIDField(default=uuid.uuid4, editable=False)),
            ('resume_requested_at', models.DateTimeField(null=True, blank=True)),
            ('resume_requested_by', models.ForeignKey(null=True, blank=True, on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
        ], options={'permissions': [('stop_remediation', 'Can stop new secure live remediation'),
            ('resume_remediation', 'Can request or independently approve resumption')],
            'constraints': [models.CheckConstraint(condition=models.Q(id=1), name='dashboard_stop_singleton')]}),
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
