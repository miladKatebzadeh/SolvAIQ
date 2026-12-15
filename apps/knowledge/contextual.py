"""Bounded, same-section neighboring context for ranked runbook chunks.

No generated summaries, no new ranking candidates, no index writes.
"""
import hashlib
import os
from collections import Counter

from django.db.models.functions import Length
from apps.knowledge.ingestion import chunk_markdown, parse_front_matter
from apps.knowledge.models import KnowledgeDocument

MAX_DOCUMENT_CHARS = 262144
MAX_DOCUMENTS = 8
MAX_ANCHORS = 12
MAX_NEIGHBOR_CHARS = 1200
MAX_CONTEXT_CHARS = 3600
_PREFIX = ('Title:', 'Section:', 'Component:', 'Keywords:')


def body_only(text):
    lines = text.split('\n', 5)
    if len(lines) == 6 and not lines[4] and all(lines[i].startswith(p) for i,p in enumerate(_PREFIX)):
        return lines[5].strip()
    return text.strip()


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def augment(results):
    """Attach neighbors only after validating the anchor against current SQL.

    Results retain original text and ordering. A changed or unverifiable anchor
    never receives context. This is not a transactional cross-store snapshot.
    """
    meta = {'algorithm':'same_section_neighbors_v1', 'status':'no_candidates',
        'anchors_enriched':0, 'context_chars':0, 'skipped':{}}
    if not results:
        return results, meta
    if os.getenv('OPSHUB_WORKSPACE_ID'):
        return results, {**meta,'status':'unavailable'}
    ids = list(dict.fromkeys(row['document_id'] for row in results[:MAX_ANCHORS]
        if type(row.get('document_id')) is int))[:MAX_DOCUMENTS]
    # Check length before fetching text; never load full oversized PDF bodies.
    docs = {doc.pk:doc for doc in KnowledgeDocument.objects.filter(pk__in=ids,
        archived_at__isnull=True, collection__archived_at__isnull=True)
        .annotate(_chars=Length('content')).filter(_chars__lte=MAX_DOCUMENT_CHARS)
        .only('id','content','index_revision','index_status')}
    cache = {}
    used = {(r.get('document_id'),r.get('chunk')) for r in results}
    skipped = Counter()
    output = []
    for i,row in enumerate(results):
        item = dict(row)
        output.append(item)
        pk, index = row.get('document_id'),row.get('chunk')
        if i >= MAX_ANCHORS or pk not in ids or meta['context_chars'] >= MAX_CONTEXT_CHARS:
            skipped['budget'] += 1
            continue
        doc = docs.get(pk)
        if doc is None:
            skipped['document_unavailable'] += 1
            continue
        if pk not in cache:
            try:
                _,body = parse_front_matter(doc.content)
            except ValueError:
                body = doc.content
            cache[pk] = chunk_markdown(body, with_sections=True)
        chunks = cache[pk]
        if type(index) is not int or not 0 <= index < len(chunks) or body_only(row.get('text') or '') != chunks[index][1]:
            skipped['anchor_mismatch'] += 1
            continue
        # Chroma-only hits must still reference the current revision. SQL
        # hits are compared directly to the current content above.
        if 'postgres' not in row.get('retrieval_channels', []):
            rev = row.get('_context_revision')
            if (doc.index_revision is None and rev) or (doc.index_revision is not None and
                    (doc.index_status != 'ready' or rev != str(doc.index_revision))):
                skipped['revision_mismatch'] += 1
                continue
        section_id, anchor_text = chunks[index]
        if len(anchor_text) > MAX_NEIGHBOR_CHARS:
            skipped['budget'] += 1
            continue
        neighbors = []
        for neighbor in (index-1,index+1):
            if not 0 <= neighbor < len(chunks) or (pk,neighbor) in used:
                continue
            neighbor_section, text = chunks[neighbor]
            if neighbor_section != section_id:
                continue
            if len(text)>MAX_NEIGHBOR_CHARS or len(text)+meta['context_chars']>MAX_CONTEXT_CHARS:
                skipped['budget'] += 1
                continue
            neighbors.append({'chunk':neighbor,'text':text,'sha256':digest(text)})
            used.add((pk,neighbor))
            meta['context_chars'] += len(text)
        if neighbors:
            item['context'] = {'document_id':pk,'anchor_chunk':index,
                'anchor_sha256':digest(anchor_text),'neighbors':neighbors}
            meta['anchors_enriched'] += 1
    meta['skipped'] = dict(sorted(skipped.items()))
    meta['status'] = 'applied' if meta['anchors_enriched'] else 'unchanged'
    return output,meta


def model_context(results):
    """Render separately from observed telemetry, with unambiguous source labels.

    Bounded by augment's content budget plus short labels; no model-supplied
    citation identifiers or raw metadata are interpreted.
    """
    lines = []
    for hit in results[:3]:
        context = hit.get('context')
        if not context:
            continue
        lines.append(f"Runbook document {context['document_id']} chunk {context['anchor_chunk']} "
            f"(ranked anchor; reference only):\n{body_only(hit['text'])[:MAX_NEIGHBOR_CHARS]}")
        for neighbor in context['neighbors']:
            lines.append(f"Runbook document {context['document_id']} chunk {neighbor['chunk']} "
                f"(neighbor of ranked chunk {context['anchor_chunk']}; reference only):\n{neighbor['text']}")
    return '\n\n'.join(lines)
