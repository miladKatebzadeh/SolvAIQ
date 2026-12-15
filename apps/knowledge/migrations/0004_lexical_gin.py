"""Native PostgreSQL partial expression index; no SQLite schema change."""
from django.db import migrations

# Freeze the expression in the migration. Do not import runtime search code.
NAME = 'knowledge_fts_v1_gin'
FROM_CHARS = 'يىك۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩‌_.:/-'
TO_CHARS = 'ییک01234567890123456789      '
VECTOR = (
    f"(setweight(to_tsvector('pg_catalog.simple'::regconfig, translate(title, '{FROM_CHARS}', '{TO_CHARS}')), 'A') || "
    f"setweight(to_tsvector('pg_catalog.simple'::regconfig, translate(content, '{FROM_CHARS}', '{TO_CHARS}')), 'D'))"
)


def build(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    # A failed concurrent build can leave an invalid index. Remove only that
    # known index, allowing a migration retry without dropping a valid index.
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("""
            SELECT i.indisvalid AND i.indisready
            FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid=i.indexrelid
            WHERE i.indrelid='knowledge_knowledgedocument'::regclass AND c.relname=%s
        """, [NAME])
        row = cursor.fetchone()
        if row and not row[0]:
            cursor.execute(f'DROP INDEX CONCURRENTLY {NAME}')
        if not row or not row[0]:
            cursor.execute(f'CREATE INDEX CONCURRENTLY {NAME} ON knowledge_knowledgedocument '
                f'USING GIN ({VECTOR}) WHERE archived_at IS NULL AND octet_length(content) <= 262144')


def remove(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {NAME}')


class Migration(migrations.Migration):
    atomic = False
    dependencies = [('knowledge', '0003_pdf_job')]
    operations = [migrations.RunPython(build, remove, atomic=False)]
