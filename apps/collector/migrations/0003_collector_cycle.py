from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('collector', '0002_collection_progress')]
    operations = [
        migrations.CreateModel(
            name='CollectorCycle',
            fields=[
                ('id', models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ('last_started', models.DateTimeField(blank=True, null=True)),
                ('last_finished', models.DateTimeField(blank=True, null=True)),
                ('next_due', models.DateTimeField(blank=True, null=True)),
                ('status', models.CharField(default='idle', max_length=16)),
                ('failed_steps', models.JSONField(blank=True, default=list)),
            ],
        ),
    ]
