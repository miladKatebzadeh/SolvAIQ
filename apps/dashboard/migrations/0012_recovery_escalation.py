import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0011_remediation_dispatch'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(name='RecoveryEscalation', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('reason', models.CharField(max_length=32)),
            ('snapshot', models.JSONField()),
            ('revision', models.CharField(max_length=64)),
            ('created_at', models.DateTimeField(auto_now_add=True)),
            ('reviewed_at', models.DateTimeField(null=True, blank=True)),
            ('review_note', models.TextField(blank=True)),
            ('dispatch', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name='escalation', to='dashboard.remediationdispatch')),
            ('reviewed_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
        ], options={'permissions': [('review_recoveryescalation', 'Can acknowledge live recovery escalation')]}),
    ]
