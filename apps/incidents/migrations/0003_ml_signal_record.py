import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('incidents', '0002_handoff_and_alert_identity')]
    operations = [
        migrations.CreateModel(
            name='MLSignalRecord',
            fields=[
                ('signal_id', models.CharField(max_length=64, primary_key=True, serialize=False)),
                ('resource', models.CharField(max_length=255)),
                ('kind', models.CharField(max_length=32)),
                ('observed_at', models.DateTimeField()),
                ('expires_at', models.DateTimeField()),
                ('snapshot', models.JSONField()),
                ('captured_at', models.DateTimeField(auto_now_add=True)),
                ('state', models.CharField(choices=[('pending','Pending'),('promoted','Promoted'),
                    ('dismissed','Dismissed')], default='pending', max_length=12)),
                ('decided_at', models.DateTimeField(blank=True, null=True)),
                ('incident', models.ForeignKey(blank=True, null=True,
                    on_delete=django.db.models.deletion.PROTECT, related_name='ml_signals', to='incidents.incident')),
            ],
            options={
                'indexes': [
                    models.Index(fields=['state','expires_at'], name='mlsig_state_exp_idx'),
                    models.Index(fields=['resource','-observed_at'], name='mlsig_resource_time_idx'),
                ],
                'constraints': [
                    models.CheckConstraint(condition=models.Q(expires_at__gt=models.F('observed_at')),
                        name='mlsig_positive_lifetime'),
                    models.CheckConstraint(condition=(
                        models.Q(state='pending',decided_at__isnull=True,incident__isnull=True) |
                        models.Q(state='dismissed',decided_at__isnull=False,incident__isnull=True) |
                        models.Q(state='promoted',decided_at__isnull=False,incident__isnull=False)),
                        name='mlsig_decision_consistent'),
                ],
            },
        ),
    ]
