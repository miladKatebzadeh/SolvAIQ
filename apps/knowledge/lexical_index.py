"""PostgreSQL-native document candidate index, not corpus-wide BM25 scoring.

The functional partial GIN index is maintained by PostgreSQL on every write,
including bulk operations. SQLite remains supported without the index.
"""
from django.db import connection, transaction

from apps.knowledge.models import KnowledgeDocument

INDEX_NAME = 'knowledge_fts_v1_gin'
MAX_DOCUMENT_BYTES = 262144
MAX_TERMS = 16
MAX_DOCUMENTS = 80
# Fixed SQL identifiers and expressions only. All query text is bound.
# Translate Persian/Arabic variants and decimal digits. Technical separators
# are spaces, so identifier components are independently searchable.
FROM_CHARS = 'يىك۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩‌_.:/-'
TO_CHARS = 'ییک01234567890123456789      '
def normalized(column):
    return f"translate({column}, '{FROM_CHARS}', '{TO_CHARS}')"


def vector(prefix=''):
    title = normalized(prefix + 'title')
    body = normalized(prefix + 'content')
    return (
        f"(setweight(to_tsvector('pg_catalog.simple'::regconfig, {title}), 'A') || "
        f"setweight(to_tsvector('pg_catalog.simple'::regconfig, {body}), 'D'))"
    )


def eligible(prefix=''):
    return f"{prefix}archived_at IS NULL AND octet_length({prefix}content) <= {MAX_DOCUMENT_BYTES}"


def index_ready():
    if connection.vendor != 'postgresql':
        return False
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT i.indisvalid AND i.indisready
            FROM pg_catalog.pg_index i
            JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
            WHERE i.indrelid = 'knowledge_knowledgedocument'::regclass
              AND c.relname = %s
        """, [INDEX_NAME])
        row = cursor.fetchone()
    return bool(row and row[0])


def candidates(weights, limit=MAX_DOCUMENTS):
    """Retrieve only currently visible documents with a bounded indexed query."""
    if connection.vendor != 'postgresql':
        raise ValueError('Indexed lexical search requires PostgreSQL.')
    if type(limit) is not int or not 1 <= limit <= MAX_DOCUMENTS:
        raise ValueError('Invalid indexed candidate limit.')
    if not index_ready():
        raise ValueError('The lexical GIN index is missing or invalid; apply migrations.')
    terms = sorted(weights, key=lambda term: (-weights[term], -len(term), term))[:MAX_TERMS]
    if not terms:
        return []
    # plainto_tsquery parses each bound term as text, never user-supplied
    # tsquery operators. OR across terms retains broad candidate recall.
    query = ' || '.join("plainto_tsquery('pg_catalog.simple'::regconfig, %s)" for _ in terms)
    expr = vector('d.')
    sql = f"""
        SELECT d.*
        FROM knowledge_knowledgedocument d
        JOIN knowledge_knowledgecollection c ON c.id = d.collection_id
        CROSS JOIN (SELECT ({query}) AS terms) q
        WHERE {eligible('d.')} AND c.archived_at IS NULL
          AND {expr} @@ q.terms
        ORDER BY ts_rank({expr}, q.terms, 32) DESC, d.id ASC
        LIMIT %s
    """
    # Preserve the caller's prior statement timeout, including when invoked
    # inside an outer transaction. A timeout fails this retrieval explicitly.
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('statement_timeout')")
            previous = cursor.fetchone()[0]
            # Never lengthen an existing shorter timeout.
            cursor.execute("SELECT setting::bigint FROM pg_settings WHERE name = 'statement_timeout'")
            existing = cursor.fetchone()[0]
            bounded = min(existing, 3000) if existing else 3000
            cursor.execute("SELECT set_config('statement_timeout', %s, true)", [str(bounded)])
        rows = list(KnowledgeDocument.objects.raw(sql, [*terms, limit]))
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('statement_timeout', %s, true)", [previous])
    return rows
