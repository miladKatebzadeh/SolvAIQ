# Advanced RAG — 8.5.1 bounded BM25 + hybrid retrieval

Opt-in upgrade of the existing runbook retrieval API. No schema migration,
search-service deployment, new Python package or embedding rebuild required.
Set in the application's runtime environment and restart web and diagnostic
workers:

```dotenv
OPSHUB_RAG_BM25_ENABLED=1
```

Default off. Unset or set 0 to return to the prior ranking. This branch is
based on master and does not depend on the unmerged MCP extension.

## Ranking

SQL is authoritative for active documents/collections and vector revision
readiness. The existing lexical relevance gate is retained: a candidate must
contain a matching normalized term (direct or configured synonym), even if
the vector similarity is high. Chroma metadata-family filtered and unfiltered
candidates are combined with a bounded SQL candidate pool. Duplicate
(document ID, chunk number) identities are merged; current SQL content wins
when both channels return a chunk. The best finite vector distance is kept.

BM25 uses k1=1.2, b=0.75, candidate-pool inverse document frequency, body
length normalization, and weighted field term frequencies (body 1, title 3,
keywords 2, heading 1.5). Direct query tokens weigh 1, expanded synonyms 0.5.
This is not corpus-wide BM25 or a full BM25F implementation. Unicode
normalization, Persian character/digit normalization and technical identifier
components improve token matching. SQL substring prefiltering does not
implement all these normalization rules; some equivalent spellings may be
missed, especially when Chroma is unavailable.

Reciprocal rank fusion: 0.6/(60+lexical rank) + 0.4/(60+vector rank), when a
finite distance exists; metadata family match adds 0.0005. Deterministic
document/chunk tie breaks and at most two results per document. Relevance
scores are ranking heuristics, not calibrated probabilities or confidence.
The new optional response fields ranking, retrieval_channels, lexical_rank
and vector_rank make the result explainable. Existing result keys remain.
No inference call, reranker model, or automated execution is added.

## Bounded work and known recall tradeoffs

- Queries capped at 4096 characters, 32 direct / 64 total terms.
- SQL considers 16 terms, up to 80 active documents with <=262144 content
  characters, ranked by title/body matches before recency, and 8 candidate
  chunks per document. Larger documents remain searchable via valid Chroma
  chunks, but not via this SQL fallback.
- Chroma requests are bounded by the existing candidate limits with final
  result limit 50. Overall pool capped at 1600 unique chunks; chunks over
  8192 characters skipped. SQL still uses substring scans, so this is not a
  scalable full-text index. Very large knowledge bases need an indexed
  corpus-wide lexical search backend and load/recall measurements.
- With Chroma unavailable, SQL lexical retrieval continues. With SQL
  unavailable, retrieval cannot safely establish document visibility.
- Existing legacy vector behavior is unchanged: legacy unversioned vectors
  do not offer the same revision guarantees as versioned documents. Use the
  existing reindex command when migrating old vectors. As before, queries
  are not one atomic snapshot across SQL and Chroma.

## Validation

```sh
python manage.py test apps.knowledge.tests apps.knowledge.test_index_queue
```

Regression tests cover term frequency, length normalization, rare terms,
Persian/technical tokenization, deterministic ranking, duplicate fusion,
archive/revision gates, bounded prefilter, opt-out and SQL fallback. CI
runs against SQLite (existing regression job) and PostgreSQL (new workflow).
Chroma is mocked for ranking and revision cases; no claim of measured recall,
MRR, latency improvement or real model quality is made. Next: labeled RAG
evaluation corpus, corpus-wide lexical indexing, then optional cross-encoder
reranking with measured quality and latency budgets.
