from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0006_isolated_run')]
    operations = [
        migrations.CreateModel(name='RecoveryCheck', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('status', models.CharField(default='pending', max_length=20)),
            ('reason', models.CharField(default='Waiting for post-report telemetry.', max_length=160)),
            ('checked_at', models.DateTimeField(db_index=True)),
            ('deadline', models.DateTimeField()),
            ('samples', models.JSONField(blank=True, default=list)),
            ('baseline', models.CharField(blank=True, max_length=64)),
            ('plan', models.OneToOneField(on_delete=models.PROTECT, related_name='recovery',
                to='dashboard.remediationplan')),
            ('report', models.OneToOneField(on_delete=models.PROTECT, to='dashboard.planevent')),
        ]),
    ]
