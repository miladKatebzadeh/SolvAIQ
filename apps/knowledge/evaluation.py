"""Offline document-level retrieval evaluation (no LLM, ingestion or mutation)."""
import hashlib
import json
import math
import re
from collections import Counter
from statistics import fmean
from time import perf_counter

VERSION = 1
MAX_BYTES = 1024 * 1024
MAX_CASES = 200
MAX_LABELS = 50
MAX_K = 25
MODES = ('legacy', 'bm25')
FAMILIES = ('container_runtime', 'deployment_regression', 'ci_failure', 'metric_anomaly')
SOURCES = ('hybrid', 'chroma', 'postgres_fallback', 'none')
METRICS = ('precision', 'recall', 'mrr', 'ndcg')
CASE_ID = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')


class EvaluationError(ValueError):
    pass


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise EvaluationError('Duplicate JSON keys are not allowed.')
        result[key] = value
    return result


def parse_dataset(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
        raise EvaluationError('Dataset must be UTF-8 JSON of at most 1 MiB.')
    try:
        dataset = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        raise EvaluationError('Invalid dataset JSON.') from None
    if not isinstance(dataset, dict) or set(dataset) != {'version', 'cases'} or type(dataset['version']) is not int or dataset['version'] != VERSION:
        raise EvaluationError('Expected version 1 and cases.')
    rows = dataset['cases']
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_CASES:
        raise EvaluationError('Dataset must contain 1–200 cases.')
    seen = set()
    cases = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'id', 'query', 'incident_family', 'relevance'}:
            raise EvaluationError('Each case requires id, query, incident_family and relevance.')
        key, query, family, labels = (row[k] for k in ('id', 'query', 'incident_family', 'relevance'))
        if (not isinstance(key, str) or not CASE_ID.fullmatch(key) or key in seen
                or not isinstance(query, str) or not query.strip() or len(query) > 4096
                or (family is not None and family not in FAMILIES)
                or not isinstance(labels, list) or len(labels) > MAX_LABELS):
            raise EvaluationError('Invalid or duplicate case, query, family or label count.')
        seen.add(key)
        relevance = {}
        for label in labels:
            if not isinstance(label, dict) or set(label) != {'document_id', 'grade'}:
                raise EvaluationError('Labels require document_id and grade.')
            pk, grade = label['document_id'], label['grade']
            if (type(pk) is not int or not 1 <= pk <= 2**63-1 or pk in relevance
                    or type(grade) is not int or not 1 <= grade <= 3):
                raise EvaluationError('Invalid or duplicate document label.')
            relevance[pk] = grade
        cases.append({'id': key, 'query': query, 'incident_family': family, 'relevance': relevance})
    return cases, hashlib.sha256(raw).hexdigest()


def document_ranking(results, k):
    if not isinstance(results, list):
        raise EvaluationError('Invalid retrieval result.')
    ranking = []
    seen = set()
    for row in results:
        pk = row.get('document_id') if isinstance(row, dict) else None
        if type(pk) is not int or pk < 1:
            raise EvaluationError('Invalid retrieved document ID.')
        if pk not in seen:
            seen.add(pk)
            ranking.append(pk)
            if len(ranking) == k:
                break
    return ranking


def score(ranking, relevance, k):
    # Deduplication happens before scoring. Missing slots are nonrelevant.
    if not relevance:
        return {'abstained': not ranking}
    hits = [i for i, pk in enumerate(ranking[:k], 1) if pk in relevance]
    dcg = sum((2**relevance.get(pk, 0)-1)/math.log2(i+1)
        for i, pk in enumerate(ranking[:k], 1))
    ideal = sorted(relevance.values(), reverse=True)[:k]
    idcg = sum((2**grade-1)/math.log2(i+1) for i, grade in enumerate(ideal, 1))
    return {'precision': len(hits)/k, 'recall': len(hits)/len(relevance),
        'mrr': 1/hits[0] if hits else 0.0, 'ndcg': dcg/idcg}


def percentile(values, p):
    if not values:
        return None
    values = sorted(values)
    return round(values[max(0, math.ceil(p*len(values))-1)], 3)


def summary(rows, mode):
    successful = [row for row in rows if row[mode]['status'] == 'ok']
    positives = [row[mode]['metrics'] for row in successful if 'precision' in row[mode]['metrics']]
    negatives = [row[mode]['metrics']['abstained'] for row in successful if 'abstained' in row[mode]['metrics']]
    timings = [t for row in rows for t in row[mode]['latency_ms']]
    sources = Counter(source for row in rows for source in row[mode]['sources'])
    return {'successful_cases': len(successful), 'failed_cases': len(rows)-len(successful),
        'positive_cases_scored': len(positives), 'negative_cases_scored': len(negatives),
        **{metric: round(fmean(row[metric] for row in positives), 6) if positives else None for metric in METRICS},
        'negative_abstention_rate': round(fmean(negatives), 6) if negatives else None,
        'unstable_cases': sum(row[mode]['unstable'] for row in successful),
        'latency_ms': {'samples': len(timings), 'mean': round(fmean(timings), 3) if timings else None,
            'p50': percentile(timings, .5), 'p95': percentile(timings, .95)},
        'source_counts': dict(sorted(sources.items()))}


def evaluate(cases, retrieve, *, k=5, repeats=1, use_vector=False, indexed=False, rerank=False, expand=False):
    if type(k) is not int or not 1 <= k <= MAX_K or type(repeats) is not int or not 1 <= repeats <= 5:
        raise EvaluationError('k must be 1–25 and repeats 1–5.')
    if type(use_vector) is not bool:
        raise EvaluationError('Invalid vector mode.')
    if type(indexed) is not bool:
        raise EvaluationError('Invalid indexed mode.')
    if type(rerank) is not bool:
        raise EvaluationError('Invalid rerank mode.')
    if type(expand) is not bool:
        raise EvaluationError('Invalid expansion mode.')
    modes = MODES + (('cross_encoder',) if rerank else ()) + (('expanded',) if expand else ())
    rows = []
    for case_no, case in enumerate(cases):
        row = {'id': case['id'], 'incident_family': case['incident_family'],
            'relevant_documents': len(case['relevance'])}
        runs = {mode: [] for mode in modes}
        for repeat in range(repeats):
            # Alternate order across cases and repeats to reduce warm-cache bias.
            offset = (case_no+repeat) % len(modes)
            order = modes[offset:] + modes[:offset]
            for mode in order:
                start = perf_counter()
                try:
                    result = retrieve(case['query'], incident_family=case['incident_family'],
                        limit=2*k, advanced=mode != 'legacy', use_vector=use_vector,
                        lexical_index=indexed and mode != 'legacy', rerank_enabled=mode == 'cross_encoder', expansion_enabled=mode == 'expanded', contextual_enabled=False)
                    elapsed = (perf_counter()-start)*1000
                    if not isinstance(result, dict) or result.get('source') not in SOURCES:
                        raise EvaluationError('Invalid retrieval result.')
                    ranking = document_ranking(result.get('results'), k)
                    if mode == 'cross_encoder':
                        status = result.get('reranking', {}).get('status')
                        if status != ('applied' if ranking else 'no_candidates'):
                            raise EvaluationError('Reranking unavailable; no fallback scores accepted.')
                    if mode == 'expanded' and result.get('query_expansion', {}).get('status') not in ('applied', 'unchanged', 'skipped'):
                        raise EvaluationError('Expansion metadata missing.')
                    runs[mode].append((ranking, round(elapsed, 3), result['source']))
                except Exception:
                    # No exception body or query text in evaluation output.
                    runs[mode].append(None)
        for mode in modes:
            samples = [r for r in runs[mode] if r is not None]
            record = {'status': 'ok' if len(samples) == repeats else 'error',
                'successful_repeats': len(samples), 'latency_ms': [r[1] for r in samples],
                'sources': [r[2] for r in samples], 'unstable': False}
            if record['status'] == 'ok':
                ranking = samples[0][0]
                record.update(ranking=ranking, metrics=score(ranking, case['relevance'], k),
                    unstable=any(r[0] != ranking for r in samples[1:]))
            row[mode] = record
        rows.append(row)
    summaries = {mode: summary(rows, mode) for mode in modes}
    paired = [r for r in rows if all(r[m]['status']=='ok' for m in MODES)]
    positives = [r for r in paired if r['relevant_documents']]
    negatives = [r for r in paired if not r['relevant_documents']]
    delta = {metric: round(fmean(r['bm25']['metrics'][metric]-r['legacy']['metrics'][metric]
        for r in positives), 6) if positives else None for metric in METRICS}
    delta['negative_abstention_rate'] = round(fmean(int(r['bm25']['metrics']['abstained'])-
        int(r['legacy']['metrics']['abstained']) for r in negatives), 6) if negatives else None
    report = {'version': VERSION, 'k': k, 'chunk_fetch_limit': 2*k, 'repeats': repeats,
        'vector_requested': use_vector, 'indexed_bm25_requested': indexed, 'case_count': len(rows),
        'paired_cases': len(paired), 'paired_positive_cases': len(positives),
        'paired_negative_cases': len(negatives), 'summary': summaries,
        'bm25_minus_legacy': delta, 'cases': rows}
    if rerank:
        pairs = [r for r in rows if r['bm25']['status'] == r['cross_encoder']['status'] == 'ok']
        positive_pairs = [r for r in pairs if r['relevant_documents']]
        negative_pairs = [r for r in pairs if not r['relevant_documents']]
        report['cross_encoder_paired_cases'] = len(pairs)
        report['cross_encoder_minus_bm25'] = {metric: round(fmean(
            r['cross_encoder']['metrics'][metric]-r['bm25']['metrics'][metric] for r in positive_pairs), 6)
            if positive_pairs else None for metric in METRICS}
        report['cross_encoder_minus_bm25']['negative_abstention_rate'] = round(fmean(
            int(r['cross_encoder']['metrics']['abstained'])-int(r['bm25']['metrics']['abstained'])
            for r in negative_pairs), 6) if negative_pairs else None
    if expand:
        pairs = [r for r in rows if r['bm25']['status'] == r['expanded']['status'] == 'ok']
        positive_pairs = [r for r in pairs if r['relevant_documents']]
        negative_pairs = [r for r in pairs if not r['relevant_documents']]
        report['expanded_paired_cases'] = len(pairs)
        report['expanded_minus_bm25'] = {metric: round(fmean(
            r['expanded']['metrics'][metric]-r['bm25']['metrics'][metric] for r in positive_pairs), 6)
            if positive_pairs else None for metric in METRICS}
        report['expanded_minus_bm25']['negative_abstention_rate'] = round(fmean(
            int(r['expanded']['metrics']['abstained'])-int(r['bm25']['metrics']['abstained'])
            for r in negative_pairs), 6) if negative_pairs else None
    return report
