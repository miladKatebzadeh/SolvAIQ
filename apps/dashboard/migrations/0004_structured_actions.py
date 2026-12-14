from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0003_controlled_workflow')]
    operations = [
        migrations.AddField(model_name='remediationplan', name='schema_version',
            field=models.PositiveSmallIntegerField(default=1)),
        migrations.AddField(model_name='remediationplan', name='action_snapshot',
            field=models.JSONField(blank=True, default=list)),
    ]
