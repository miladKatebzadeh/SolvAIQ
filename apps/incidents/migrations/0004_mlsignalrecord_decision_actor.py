from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('incidents', '0003_ml_signal_record')]
    operations = [
        migrations.AddField(model_name='mlsignalrecord', name='decision_actor',
            field=models.CharField(max_length=160, blank=True, default='')),
    ]
