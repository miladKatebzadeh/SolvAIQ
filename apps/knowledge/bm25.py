"""Bounded candidate-pool BM25 + reciprocal rank fusion.

No dependency on an external search engine. IDF is computed over the
retrieved pool, not the full knowledge corpus. The relevance gate is retained.
"""
import math
import re
import unicodedata
from collections import Counter

K1 = 1.2
B = 0.75
RRF_K = 60
MAX_QUERY_CHARS = 4096
MAX_TERMS = 32
MAX_TEXT = 8192
MAX_POOL = 1600

_TOKEN = re.compile(r'[^\W_]+(?:[_.:/-][^\W_]+)*', re.UNICODE)


def tokenize(value, stopwords=()):
    text = unicodedata.normalize('NFKC', str(value or '')[:MAX_TEXT]).casefold()
    text = text.replace('ي', 'ی').replace('ى', 'ی').replace('ك', 'ک').replace('\u200c', ' ')
    text = ''.join(str(unicodedata.decimal(c)) if c.isdecimal() else c
        for c in text if unicodedata.category(c) not in ('Mn', 'Me'))
    result = []
    for token in _TOKEN.findall(text):
        if len(token) < 2 or len(token) > 128 or token in stopwords:
            continue
        # Preserve full technical identifiers and useful component terms.
        # Do not count an identical component twice for simple words.
        result.append(token)
        result.extend(part for part in re.split(r'[_.:/-]', token)
            if part != token and 2 <= len(part) <= 128 and part not in stopwords)
    return result


def query_weights(query, stopwords, synonyms):
    direct = list(dict.fromkeys(tokenize(str(query or '')[:MAX_QUERY_CHARS], stopwords)))[:MAX_TERMS]
    weights = {term: 1.0 for term in direct}
    for term in direct:
        for synonym in sorted(synonyms.get(term, ())):
            if len(weights) >= MAX_TERMS * 2:
                break
            weights.setdefault(synonym, 0.5)
    return weights


def _fields(item, stopwords):
    body = str(item.get('text') or '')[:MAX_TEXT]
    # Both stores prepend four metadata lines. Remove only this exact prefix
    # shape so metadata boosts are not counted twice as body occurrences.
    lines = body.split('\n', 5)
    if len(lines) == 6 and all(lines[i].startswith(prefix)
            for i, prefix in enumerate(('Title:', 'Section:', 'Component:', 'Keywords:'))) and not lines[4]:
        body = lines[5]
    return (Counter(tokenize(body, stopwords)),
        Counter(tokenize(item.get('title'), stopwords)),
        Counter(tokenize(item.get('keywords'), stopwords)),
        Counter(tokenize(item.get('heading_path'), stopwords)))


def _key(item):
    document_id = item.get('document_id')
    chunk = item.get('chunk')
    if type(document_id) is not int or document_id < 1:
        return None
    if isinstance(chunk, str) and chunk.isascii() and chunk.isdecimal() and len(chunk) <= 10:
        chunk = int(chunk)
    if type(chunk) is not int or not 0 <= chunk <= 2147483647:
        return None
    return document_id, chunk


def _distance(value):
    if type(value) in (float, int) and -1e20 <= value <= 1e20 and math.isfinite(value):
        return value
    return None


def rank_candidates(vector, lexical, weights, stopwords, family_match):
    """Merge by canonical chunk identity, score unique candidates, fuse ranks."""
    merged = {}
    for channel, rows in (('chroma', vector), ('postgres', lexical)):
        for row in rows[:MAX_POOL]:
            key = _key(row)
            text = row.get('text')
            if key is None or not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
                continue
            if key not in merged and len(merged) >= MAX_POOL:
                continue
            if key not in merged:
                merged[key] = {**row, 'chunk': key[1], '_key': key,
                    'distance': None, 'retrieval_channels': []}
            item = merged[key]
            if channel not in item['retrieval_channels']:
                item['retrieval_channels'].append(channel)
            if channel == 'chroma':
                distance = _distance(row.get('distance'))
                if distance is not None and (item['distance'] is None or distance < item['distance']):
                    item['distance'] = distance
            else:
                # Current SQL text and metadata take precedence over vector copies.
                for field in ('text', 'title', 'keywords', 'heading_path', 'section', 'component'):
                    item[field] = row.get(field)
            item['retrieval_source'] = 'chroma' if 'chroma' in item['retrieval_channels'] else 'postgres'

    prepared = [(item, _fields(item, stopwords)) for item in merged.values()]
    n = len(prepared)
    if not n:
        return []
    # Weighted field term frequencies and candidate-pool document frequency.
    # The body length alone is normalized; title/keywords/heading are boosts.
    lengths = [sum(fields[0].values()) for _, fields in prepared]
    avg_len = max(1.0, sum(lengths) / n)
    df = Counter()
    for _, fields in prepared:
        df.update(set().union(*(set(field) for field in fields)) & weights.keys())
    idf = {term: math.log1p((n - count + 0.5) / (count + 0.5))
        for term, count in df.items()}
    scored = []
    for (item, fields), length in zip(prepared, lengths):
        matched = sorted(set().union(*(set(field) for field in fields)) & weights.keys())
        if not matched:
            continue
        norm = K1 * (1 - B + B * length / avg_len)
        score = 0.0
        for term in matched:
            tf = sum(boost * field[term] for boost, field in zip((1, 3, 2, 1.5), fields))
            score += weights[term] * idf[term] * tf * (K1 + 1) / (tf + norm)
        item['lexical_score'] = round(score, 8)
        item['matched_terms'] = matched
        item['family_match'] = family_match(item)
        scored.append(item)

    lexical_order = sorted(scored, key=lambda item: (-item['lexical_score'], item['_key']))
    vector_order = sorted((item for item in scored if item['distance'] is not None),
        key=lambda item: (item['distance'], item['_key']))
    lexical_rank = {item['_key']: rank for rank, item in enumerate(lexical_order, 1)}
    vector_rank = {item['_key']: rank for rank, item in enumerate(vector_order, 1)}
    for item in scored:
        key = item['_key']
        score = 0.6 / (RRF_K + lexical_rank[key])
        if key in vector_rank:
            score += 0.4 / (RRF_K + vector_rank[key])
        if item['family_match']:
            score += 0.0005
        item['relevance_score'] = round(score, 8)
        item['lexical_rank'] = lexical_rank[key]
        item['vector_rank'] = vector_rank.get(key)
    return sorted(scored, key=lambda item: (-item['relevance_score'],
        -item['lexical_score'], item['_key']))
