from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0004_structured_actions')]
    operations = [
        migrations.AddField(model_name='remediationplan', name='policy_snapshot',
            field=models.JSONField(blank=True, default=dict)),
    ]
