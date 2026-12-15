from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0013_remediation_stop')]
    operations = [
        migrations.AddField(model_name='remediationstopcontrol', name='resume_requested_at',
            field=models.DateTimeField(null=True, blank=True)),
    ]
