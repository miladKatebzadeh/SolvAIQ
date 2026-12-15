from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('collector', '0003_collector_cycle')]
    operations = [
        migrations.CreateModel(
            name='DockerBaseline',
            fields=[
                ('container_name', models.CharField(max_length=255, primary_key=True, serialize=False)),
                ('identity', models.CharField(max_length=128)),
                ('observed_at', models.DateTimeField()),
                ('history', models.JSONField(default=list)),
                ('result', models.JSONField(default=dict)),
            ],
        ),
    ]
