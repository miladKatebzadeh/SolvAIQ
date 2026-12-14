from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0007_recovery_check')]
    operations = [
        migrations.AddField(model_name='planevent', name='ai_rating',
            field=models.CharField(blank=True, default='', max_length=12)),
    ]
