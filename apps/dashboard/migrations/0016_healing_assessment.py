import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('dashboard', '0015_controlled_rollback')]
    operations = [
        migrations.CreateModel(name='HealingAssessment', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('snapshot', models.JSONField(default=dict)),
            ('decision', models.CharField(max_length=24)),
            ('digest', models.CharField(max_length=64)),
            ('evaluated_at', models.DateTimeField()),
            ('incident', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,
                related_name='healing_assessment', to='incidents.incident')),
        ], options={'permissions': [('view_healing_policy', 'Can view self-healing policy assessments')]}),
    ]
