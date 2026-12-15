from django.db import migrations, models


def add_revision(apps, schema_editor):
    # Support databases on which the former 0002 implementation already
    # created this field from the current ORM. Do not reset existing values.
    model = apps.get_model('mcp', 'SystemSetting')
    field = model._meta.get_field('revision')
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        columns = {col.name: col for col in connection.introspection.get_table_description(
            cursor, model._meta.db_table)}
    existing = columns.get(field.column)
    if existing is None:
        schema_editor.add_field(model, field)
    elif connection.vendor == 'postgresql':
        if connection.introspection.get_field_type(existing.type_code, existing) != 'BigIntegerField' or existing.null_ok:
            raise RuntimeError('Unexpected existing SystemSetting revision column; inspect schema before migrating.')
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1 FROM mcp_systemsetting WHERE revision < 0 LIMIT 1')
            if cursor.fetchone():
                raise RuntimeError('Invalid existing SystemSetting revision value.')


def remove_revision(apps, schema_editor):
    model = apps.get_model('mcp', 'SystemSetting')
    schema_editor.remove_field(model, model._meta.get_field('revision'))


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
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.AddField(model_name='systemsetting', name='revision',
                field=models.PositiveBigIntegerField(default=0))], database_operations=[]),
        migrations.RunPython(add_revision, remove_revision),
        migrations.RunPython(install, uninstall),
    ]
