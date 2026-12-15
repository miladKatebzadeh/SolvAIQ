from django.db import migrations, models


def install(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute("""
            CREATE FUNCTION opshub_systemsetting_revision() RETURNS trigger AS $$
            BEGIN
                NEW.revision := OLD.revision + 1;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
        """)
        schema_editor.execute("""
            CREATE TRIGGER opshub_systemsetting_revision_trigger
            BEFORE UPDATE ON mcp_systemsetting FOR EACH ROW
            EXECUTE FUNCTION opshub_systemsetting_revision()
        """)


def uninstall(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute("DROP TRIGGER IF EXISTS opshub_systemsetting_revision_trigger ON mcp_systemsetting")
        schema_editor.execute("DROP FUNCTION IF EXISTS opshub_systemsetting_revision()")


class Migration(migrations.Migration):
    dependencies = [('mcp', '0002_systemsetting')]
    operations = [
        migrations.AddField(model_name='systemsetting', name='revision', field=models.PositiveBigIntegerField(default=0)),
        migrations.RunPython(install, uninstall),
    ]
