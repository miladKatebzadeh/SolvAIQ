import logging
import re

from django.conf import settings
from django.db.models import Q, Case, When, Value, IntegerField
from django.db.models.functions import Length

from apps.knowledge import bm25

from apps.knowledge.chroma import get_chroma_collection
from apps.knowledge.ingestion import chunk_markdown, parse_front_matter
from apps.knowledge.models import KnowledgeDocument

logger = logging.getLogger(__name__)

_FAMILY_METADATA = {
    "container_runtime": {
        "section": ("container", "containers", "container_runtime", "runtime", "docker"),
        "component": ("container", "docker", "runtime"),
    },
    "deployment_regression": {
        "section": ("release", "deployment", "deploy", "deployment_regression"),
        "component": ("deploy", "deployment", "release", "rollout"),
    },
    "ci_failure": {
        "section": ("ci", "cicd", "pipeline", "build"),
        "component": ("jenkins", "ci", "pipeline", "build"),
    },
    "metric_anomaly": {
        "section": ("metrics", "metric", "monitoring", "observability"),
        "component": ("prometheus", "metrics", "monitoring"),
    },
}

_STOPWORDS = {
    "system", "alert", "status", "issue", "problem", "error", "errors",
    "the", "and", "for", "with", "from", "that", "this", "when", "what",
    "which", "into", "after", "before", "about", "please", "check",
    "container", "containers", "runtime", "docker",
}

_SYNONYMS = {
    "exited": {"exit", "exited", "stopped", "terminated", "dead", "crashed", "crash"},
    "exit": {"exit", "exited", "stopped", "terminated", "dead", "crashed", "crash"},
    "crashed": {"crash", "crashed", "exited", "terminated", "dead"},
    "failure": {"failure", "failed", "fail", "broken"},
    "failed": {"failure", "failed", "fail", "broken"},
    "fail": {"failure", "failed", "fail", "broken"},
    "rollback": {"rollback", "revert", "previous", "restore"},
}


def _normalise(value):
    text = str(value or "").lower().replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    return re.sub(r"\s+", " ", text).strip()


def _tokens(value):
    text = _normalise(value)
    raw = re.findall(r"[a-z0-9][a-z0-9_.:/-]*|[\u0600-\u06ff]{2,}", text)
    result = set()
    for token in raw:
        token = token.strip("._:/-")
        if len(token) < 3 or token in _STOPWORDS:
            continue
        if token.endswith("ies") and len(token) > 4:
            token = token[:-3] + "y"
        elif token.endswith("s") and not token.endswith("ss") and len(token) > 4:
            token = token[:-1]
        result.add(token)
    return result


def _query_terms(query):
    terms = _tokens(query)
    expanded = set(terms)
    for term in terms:
        expanded.update(_SYNONYMS.get(term, ()))
    return expanded


def _family_filter(incident_family):
    config = _FAMILY_METADATA.get(str(incident_family or "").lower())
    if not config:
        return None
    clauses = [{"section": value} for value in config["section"]]
    clauses.extend({"component": value} for value in config["component"])
    return {"$or": clauses} if len(clauses) > 1 else (clauses[0] if clauses else None)


def _family_match(metadata, incident_family):
    config = _FAMILY_METADATA.get(str(incident_family or "").lower())
    if not config:
        return False
    section = _normalise(metadata.get("section")).replace("-", "_").replace(" ", "_")
    component = _normalise(metadata.get("component")).replace("-", "_").replace(" ", "_")
    return section in config["section"] or component in config["component"]


def _candidate_from_chroma(results):
    candidates = []
    if not isinstance(results, dict):
        return candidates

    documents = results.get("documents") or []
    metadatas = results.get("metadatas") or []
    distances = results.get("distances") or []
    ids = results.get("ids") or []
    for group_index, group in enumerate(documents):
        metadata_group = metadatas[group_index] if group_index < len(metadatas) else []
        distance_group = distances[group_index] if group_index < len(distances) else []
        id_group = ids[group_index] if group_index < len(ids) else []
        for item_index, document in enumerate(group or []):
            if not isinstance(document, str) or not document.strip():
                continue
            metadata = (
                metadata_group[item_index]
                if item_index < len(metadata_group) and isinstance(metadata_group[item_index], dict)
                else {}
            )
            raw_id = str(id_group[item_index]) if item_index < len(id_group) else ""
            document_id = metadata.get("document_id")
            if document_id is None and ":" in raw_id:
                document_id = raw_id.split(":", 1)[0]
            try:
                document_id = int(document_id)
            except (TypeError, ValueError):
                document_id = None
            chunk_index = metadata.get("chunk")
            if chunk_index is None and ":" in raw_id:
                chunk_index = raw_id.rsplit(":", 1)[1]
            distance = distance_group[item_index] if item_index < len(distance_group) else None
            try:
                distance = float(distance) if distance is not None else None
            except (TypeError, ValueError):
                distance = None

            candidates.append({
                "text": document.strip(),
                "title": str(metadata.get("title") or "Runbook"),
                "document_id": document_id,
                "chunk": chunk_index,
                "section": str(metadata.get("section") or ""),
                "component": str(metadata.get("component") or ""),
                "keywords": str(metadata.get("keywords") or ""),
                "heading_path": str(metadata.get("heading_path") or ""),
                "distance": distance,
                "retrieval_source": "chroma",
                "index_revision": metadata.get("index_revision"),
                "_id": raw_id or f"{document_id}:{metadata.get('chunk', item_index)}",
            })
    return candidates


def _chroma_candidates(collection, query, incident_family, limit):
    try:
        count = collection.count()
        if not count:
            return []
        n_results = min(int(count), max(12, limit * 8))
        where = _family_filter(incident_family)
        candidates = []
        if where:
            try:
                filtered = collection.query(
                    query_texts=[query],
                    n_results=n_results,
                    where=where,
                )
                candidates.extend(_candidate_from_chroma(filtered))
            except Exception:
                logger.info("Chroma metadata-filtered retrieval unavailable; continuing with unfiltered retrieval.", exc_info=True)

        # Keep unfiltered retrieval in the candidate pool for older vectors that
        # predate front matter metadata and for metadata that is incomplete.
        try:
            results = collection.query(query_texts=[query], n_results=n_results)
            candidates.extend(_candidate_from_chroma(results))
        except Exception:
            logger.info("Unfiltered Chroma retrieval failed; retaining filtered candidates.", exc_info=True)
        return candidates
    except Exception:
        logger.exception("Chroma retrieval failed")
        return []


def _postgres_candidates(query, limit=80, *, advanced=False, weights=None):
    terms = weights if weights is not None else (bm25.query_weights(query, _STOPWORDS, _SYNONYMS) if advanced else _query_terms(query))
    if not terms:
        return []

    condition = Q()
    words = sorted(terms, key=lambda word: (-len(word), word))[:16]
    if advanced:
        words = sorted(terms, key=lambda word: (-terms[word], -len(word), word))[:16]
    for word in words:
        condition |= Q(title__icontains=word) | Q(content__icontains=word)

    rows = (
        KnowledgeDocument.objects
        .filter(archived_at__isnull=True, collection__archived_at__isnull=True)
        .filter(condition)
    )
    if advanced:
        # Bound SQL materialization and prefer matching documents over recency.
        # Large documents remain available via valid Chroma chunks.
        rows = rows.annotate(_length=Length("content")).filter(_length__lte=262144)
        score = Value(0, output_field=IntegerField())
        for word in words:
            score = score + Case(When(title__icontains=word, then=Value(3)),
                When(content__icontains=word, then=Value(1)), default=Value(0), output_field=IntegerField())
        rows = rows.annotate(_prefilter=score).order_by("-_prefilter", "-updated_at", "pk")[:limit]
    else:
        rows = rows.order_by("-updated_at")[:limit]
    return _document_candidates(rows, terms, advanced=advanced)


def _document_candidates(rows, terms, *, advanced):
    candidates = []
    for row in rows:
        metadata = row.metadata if isinstance(row.metadata, dict) else {}
        try:
            front_matter, body = parse_front_matter(row.content)
        except ValueError:
            logger.warning("Skipping front matter parsing for legacy document %s", row.pk, exc_info=True)
            front_matter, body = {}, row.content
        metadata = {**front_matter, **metadata} if advanced else {**metadata, **front_matter}
        display_title = str(metadata.get("title") or row.title)
        if advanced:
            display_title = display_title[:240]
        chunks = chunk_markdown(body)
        doc_candidates = []
        for index, chunk in enumerate(chunks):
            prefix = [
                f"Title: {display_title}",
                f"Section: {metadata.get('section', '')}",
                f"Component: {metadata.get('component', '')}",
                f"Keywords: {', '.join(metadata.get('keywords', [])) if isinstance(metadata.get('keywords'), list) else metadata.get('keywords', '')}",
            ]
            text = "\n".join(item for item in prefix if item.strip()) + "\n\n" + chunk
            doc_candidates.append({
                "text": text,
                "title": display_title,
                "document_id": row.pk,
                "chunk": index,
                "section": str(metadata.get("section") or ""),
                "component": str(metadata.get("component") or ""),
                "keywords": " ".join(str(item) for item in metadata.get("keywords", []))
                    if isinstance(metadata.get("keywords"), list)
                    else str(metadata.get("keywords") or ""),
                "heading_path": " / ".join(line.strip() for line in chunk.splitlines() if line.lstrip().startswith("#"))[:1000] if advanced else "",
                "distance": None,
                "retrieval_source": "postgres",
                "_id": f"pg:{row.pk}:{index}",
            })
        if advanced:
            def pre_score(item):
                fields = bm25.tokenize(item["text"], _STOPWORDS)
                return sum(terms.get(term, 0) for term in set(fields))
            doc_candidates = [item for item in doc_candidates if len(item["text"]) <= bm25.MAX_TEXT]
            doc_candidates.sort(key=lambda item: (-pre_score(item), item["chunk"]))
            doc_candidates = doc_candidates[:8]
        candidates.extend(doc_candidates)
    return candidates


def _score_candidate(candidate, query_terms, incident_family):
    title_terms = _tokens(candidate.get("title"))
    keyword_terms = _tokens(candidate.get("keywords"))
    heading_terms = _tokens(candidate.get("heading_path"))
    text_terms = _tokens(candidate.get("text"))
    matched = query_terms & (title_terms | keyword_terms | heading_terms | text_terms)
    if not matched:
        return None

    title_hits = len(query_terms & title_terms)
    keyword_hits = len(query_terms & keyword_terms)
    heading_hits = len(query_terms & heading_terms)
    body_hits = len(query_terms & text_terms)
    family_match = _family_match(candidate, incident_family)
    lexical_score = (title_hits * 6) + (keyword_hits * 5) + (heading_hits * 3) + body_hits
    if family_match:
        lexical_score += 2

    candidate["lexical_score"] = lexical_score
    candidate["matched_terms"] = sorted(matched)
    candidate["family_match"] = family_match
    return candidate


def retrieve_runbooks(query, incident_family=None, limit=3, *, advanced=None, use_vector=True, lexical_index=None, rerank_enabled=None, expansion_enabled=None, contextual_enabled=None):
    """Hybrid metadata-aware retrieval with a lexical relevance gate."""
    advanced = settings.OPSHUB_RAG_BM25_ENABLED if advanced is None else advanced
    contextual = advanced and (settings.OPSHUB_RAG_CONTEXTUAL_ENABLED if contextual_enabled is None else contextual_enabled)
    expanding = advanced and (settings.OPSHUB_RAG_QUERY_EXPANSION_ENABLED if expansion_enabled is None else expansion_enabled)
    reranking = advanced and (settings.OPSHUB_RAG_RERANK_ENABLED if rerank_enabled is None else rerank_enabled)
    indexed = advanced and (settings.OPSHUB_RAG_LEXICAL_INDEX_ENABLED if lexical_index is None else lexical_index)
    limit = max(1, int(limit))
    if advanced:
        limit = min(limit, 50)
        query = str(query or "")[:bm25.MAX_QUERY_CHARS]
    query_terms = bm25.query_weights(query, _STOPWORDS, _SYNONYMS) if advanced else _query_terms(query)
    expansion = None
    if expanding:
        from apps.knowledge.query_expansion import expand
        expansion = expand(query, query_terms, _STOPWORDS)
        query_terms = expansion.weights
    if not query_terms:
        return {
            "results": [],
            "source": "none",
            "candidate_count": 0,
            "filters": [],
            **({"contextual_retrieval": {"algorithm": "same_section_neighbors_v1", "status": "no_candidates", "anchors_enriched": 0, "context_chars": 0, "skipped": {}}} if contextual else {}),
            **({"query_expansion": expansion.metadata()} if expansion is not None else {}),
            **({"reranking": {"status": "no_candidates", "scored": 0, "elapsed_ms": 0}} if reranking else {}),
            **({"ranking": {"algorithm": "bm25_rrf_v1", "idf_scope": "candidate_pool",
                "lexical_candidate_backend": "postgres_fts_gin_v1" if indexed else "substring",
                "vector_weight": 0.4, "lexical_weight": 0.6, "rrf_k": bm25.RRF_K}} if advanced else {}),
        }

    chroma_candidates = []
    if not use_vector:
        collection = None
    elif advanced:
        try:
            collection = get_chroma_collection()
        except Exception:
            logger.warning("Chroma unavailable; using bounded SQL lexical retrieval.")
            collection = None
    else:
        collection = get_chroma_collection()
    if collection is not None:
        chroma_candidates = _chroma_candidates(collection, query, incident_family, limit)
        if expansion is not None and expansion.variant:
            # Alternative query is candidate discovery only. Distances from
            # different queries are not comparable; retain original vector rank.
            extra = _chroma_candidates(collection, expansion.variant, incident_family, min(limit, 5))
            chroma_candidates.extend({**item, 'distance': None} for item in extra)

    # SQL is authoritative: an archived/deleted document must not reappear
    # through residual vectors when the vector service was unavailable.
    if chroma_candidates:
        ids = {item['document_id'] for item in chroma_candidates if item.get('document_id') is not None}
        active = {pk: (revision, state) for pk, revision, state in KnowledgeDocument.objects.filter(
            pk__in=ids, archived_at__isnull=True, collection__archived_at__isnull=True
        ).values_list('pk', 'index_revision', 'index_status')}
        def valid_revision(item):
            row = active.get(item.get('document_id'))
            if row is None:
                return False
            revision, state = row
            if revision is None:
                return not item.get('index_revision')
            return state == 'ready' and str(revision) == item.get('index_revision')
        chroma_candidates = [item for item in chroma_candidates if valid_revision(item)]
    if indexed:
        from apps.knowledge.lexical_index import candidates as indexed_documents
        postgres_candidates = _document_candidates(indexed_documents(query_terms), query_terms, advanced=True)
    else:
        if expansion is not None and expansion.added:
            postgres_candidates = _postgres_candidates(query, advanced=True, weights=query_terms)
        else:
            postgres_candidates = _postgres_candidates(query, advanced=True) if advanced else _postgres_candidates(query)
    if advanced:
        candidates = bm25.rank_candidates(chroma_candidates, postgres_candidates, query_terms,
            _STOPWORDS, lambda item: _family_match(item, incident_family))
    else:
        candidates = _legacy_rank(chroma_candidates, postgres_candidates, query_terms, incident_family)

    rerank_meta = None
    if reranking:
        from apps.knowledge.reranker import rerank
        candidates, rerank_meta = rerank(query, candidates, limit)
    selected = []
    per_document = {}
    for item in candidates:
        document_id = item.get("document_id")
        document_key = document_id if document_id is not None else item["_id"]
        if per_document.get(document_key, 0) >= 2:
            continue
        per_document[document_key] = per_document.get(document_key, 0) + 1
        result = {key: item.get(key) for key in ("text", "title", "document_id", "chunk",
            "section", "component", "distance", "lexical_score", "relevance_score", "matched_terms", "retrieval_source")}
        if advanced:
            result.update(retrieval_channels=item["retrieval_channels"], lexical_rank=item["lexical_rank"],
                vector_rank=item["vector_rank"])
        if "rerank_score" in item:
            result.update(rerank_score=item["rerank_score"], rerank_rank=item["rerank_rank"])
        if contextual:
            result['_context_revision'] = item.get('index_revision')
        selected.append(result)
        if len(selected) >= limit:
            break
    selected_sources = {channel for item in selected for channel in item.get("retrieval_channels", [item["retrieval_source"]])}
    source = "hybrid" if selected_sources == {"chroma", "postgres"} else (
        "chroma" if selected_sources == {"chroma"} else "postgres_fallback" if selected_sources == {"postgres"} else "none")
    family_config = _FAMILY_METADATA.get(str(incident_family or "").lower(), {})
    response = {"results": selected, "source": source, "candidate_count": len(candidates),
        "filters": {key: list(family_config.get(key, ())) for key in ("section", "component")}}
    if advanced:
        response["ranking"] = {"algorithm": "bm25_rrf_v1", "idf_scope": "candidate_pool",
            "lexical_candidate_backend": "postgres_fts_gin_v1" if indexed else "substring",
            "vector_weight": 0.4, "lexical_weight": 0.6, "rrf_k": bm25.RRF_K}
    if contextual:
        from apps.knowledge.contextual import augment
        response['results'], response['contextual_retrieval'] = augment(selected)
        for result in response['results']:
            result.pop('_context_revision', None)
    if expansion is not None:
        response['query_expansion'] = expansion.metadata()
    if rerank_meta is not None:
        response['reranking'] = rerank_meta
    return response


def _legacy_rank(chroma_candidates, postgres_candidates, query_terms, incident_family):
    candidates = []
    seen = set()
    for candidate in [*chroma_candidates, *postgres_candidates]:
        document_id = candidate.get("document_id")
        chunk_index = candidate.get("chunk")
        key = (
            f"{document_id}:{chunk_index}"
            if document_id is not None and chunk_index is not None
            else candidate.get("_id")
        )
        if key in seen:
            continue
        seen.add(key)
        scored = _score_candidate(candidate, query_terms, incident_family)
        if scored is not None:
            candidates.append(scored)

    # Reciprocal-rank fusion combines vector order and lexical relevance without
    # assuming that Chroma distances have a universal threshold across embeddings.
    vector_rank = {}
    vector_items = sorted(
        [item for item in candidates if item.get("distance") is not None],
        key=lambda item: item["distance"],
    )
    for rank, item in enumerate(vector_items, start=1):
        vector_rank[item["_id"]] = rank

    lexical_items = sorted(
        candidates,
        key=lambda item: item.get("lexical_score", 0),
        reverse=True,
    )
    lexical_rank = {item["_id"]: rank for rank, item in enumerate(lexical_items, start=1)}

    for item in candidates:
        rank_score = 0.0
        if item["_id"] in vector_rank:
            rank_score += 0.4 / (60 + vector_rank[item["_id"]])
        rank_score += 0.6 / (60 + lexical_rank[item["_id"]])
        if item.get("family_match"):
            rank_score += 0.0005
        item["relevance_score"] = round(rank_score, 6)

    candidates.sort(
        key=lambda item: (item["relevance_score"], item.get("lexical_score", 0)),
        reverse=True,
    )

    return candidates
