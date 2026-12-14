from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('audit', '0001_initial')]
    operations = [
        migrations.CreateModel(
            name='MCPCallEvent',
            fields=[
                ('id', models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ('call_id', models.UUIDField()),
                ('request_id', models.UUIDField(null=True)),
                ('client_id', models.CharField(max_length=128)),
                ('tool', models.CharField(max_length=40)),
                ('incident_id', models.BigIntegerField(null=True)),
                ('phase', models.CharField(choices=[('started', 'Started'), ('success', 'Success'),
                    ('denied', 'Denied'), ('error', 'Error')], max_length=12)),
                ('reason', models.CharField(blank=True, max_length=40)),
                ('duration_ms', models.PositiveIntegerField(default=0)),
                ('created_at', models.DateTimeField()),
            ],
            options={'ordering': ['-created_at', '-id'],
                'indexes': [models.Index(fields=['-created_at'], name='mcp_event_time_idx'),
                    models.Index(fields=['client_id', '-created_at'], name='mcp_event_client_idx'),
                    models.Index(fields=['call_id'], name='mcp_event_call_idx')]},
        ),
    ]
