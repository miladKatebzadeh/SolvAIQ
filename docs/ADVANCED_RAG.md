# Advanced RAG — 8.5.1 bounded BM25 + hybrid retrieval

Opt-in upgrade of the existing runbook retrieval API. No schema migration,
search-service deployment, new Python package or embedding rebuild required.
Set in the application's runtime environment and restart web and diagnostic
workers:

```dotenv
OPSHUB_RAG_BM25_ENABLED=1
```

Default off. Unset or set 0 to return to the prior ranking. The MCP integration and BM25 changes now coexist on master.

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


## 8.5.2 — labeled retrieval evaluation

Run locally against an isolated, stable copy of the knowledge corpus. No LLM
or model judge is used. No database migration or dependency is required.
Prepare a private UTF-8 JSON file containing version 1 and cases. Each case
has a unique opaque ID, query, optional incident_family (null or one of
container_runtime, deployment_regression, ci_failure, metric_anomaly), and
human-assigned document relevance labels (grade 1 marginal, 2 relevant,
3 highly relevant). Example (replace database IDs with real active IDs):
```json
{
  "version": 1,
  "cases": [
    {"id":"oom-01","query":"OOM killed memory pressure","incident_family":"container_runtime",
      "relevance":[{"document_id":42,"grade":3},{"document_id":57,"grade":1}]},
    {"id":"negative-01","query":"unrelated question","incident_family":null,"relevance":[]}
  ]
}
```
An empty relevance list is an explicitly judged negative query, not an
unlabeled case. Include representative Persian/English queries, hard
negatives and all relevant documents; incomplete labels bias scores. Never
put production secrets or private runbooks in a committed dataset.

```sh
python manage.py evaluate_rag /private/rag-cases.json --k 5 --repeats 3 > rag-report.json
# Explicit opt-in to the configured Chroma endpoint:
python manage.py evaluate_rag /private/rag-cases.json --k 5 --repeats 3 --include-vector > rag-hybrid-report.json
```
The default is SQL-only, including both strategies, and does not initialize
Chroma. Vector mode uses the configured Chroma retrieval path and may fall
back to SQL; source counts indicate what was returned, not proof that all
vector queries succeeded. Run only against trusted endpoints with a
dedicated stable evaluation corpus. The existing Chroma initializer may
create a collection if missing; provision it first. The command itself
does not ingest, reindex or modify SQL records. No global setting is toggled;
both strategies use explicit per-call options. Hosted mode is rejected.

Document-level metrics: fetch 2K chunks (max 50), deduplicate document IDs
in rank order, then evaluate first K unique documents. Precision@K uses K
as denominator even for short lists; recall uses all positive labels.
MRR@K is reciprocal rank of the first relevant document (zero on misses).
NDCG@K uses gains 2^grade-1 and logarithmic discount, normalized by ideal
label ordering. Positive cases are macro-averaged; explicit negative cases
are evaluated separately by empty-result abstention rate. Unjudged retrieved
documents count as nonrelevant. This is not chunk-level relevance, answer
faithfulness, or root-cause accuracy. Fetching 2K chunks changes candidate
depth compared with a production limit of 3.

The report includes per-case document ranks, source counts, success/failure,
first-repeat quality, repeat ranking stability, mean/p50/p95 retrieval
latency (nearest-rank percentiles), and paired BM25-minus-legacy metric
deltas. Call order alternates to reduce but not eliminate cache bias.
Timing is wall time of retrieval, not Ollama response time; failed calls
are counted separately and excluded from latency. A case with any failed
repeat is excluded from quality aggregation. The command exits nonzero
after printing JSON if either strategy fails or a labeled document's
version/timestamp/state changes. It rejects missing/archived labels before
running. This check is not a corpus-wide snapshot; freeze all corpus
writers and use the same DB/vector/embedding state for reproducibility.
No raw queries, retrieved text, credentials or exception details are
included in the report; IDs, ranks and case identifiers remain sensitive.
Dataset SHA-256 identifies the exact input bytes.

Bounds: 1 MiB, 200 cases, up to 50 labels per case and 500 distinct labels,
K 1–25, 1–5 repeats. At maximum this still represents up to 2000 retrieval
calls; use small batches and a dedicated test environment. No hard
whole-command deadline; enforce an external process timeout if needed.
No automatic promotion threshold or claim BM25 is better. CI exercises
metric math, validation and actual SQL retrieval on synthetic fixtures
in SQLite and PostgreSQL; it does not measure production RAG quality.
Next: corpus-wide indexed lexical retrieval, benchmark it against the
same labeled datasets, then introduce and evaluate reranking.


## 8.5.3 — PostgreSQL indexed lexical candidate retrieval

Native partial GIN expression index over weighted title and body
`tsvector` using explicit pg_catalog.simple configuration. No extension,
separate search service, asynchronous reindex job or duplicated index rows.
PostgreSQL maintains the index on inserts, updates, archival, restore and
deletes, including bulk SQL writes. Collection visibility is checked in
the same candidate query. The migration is PostgreSQL-only, concurrent,
non-atomic and reversible; it skips SQLite. It is applied even when the
runtime feature flag is off. Take a backup, schedule capacity for the initial
index build (disk, CPU, WAL and I/O), avoid parallel migrators, and inspect
the result before enabling. A failed concurrent build may leave an invalid
index; retrying the migration drops only its invalid named index and rebuilds.
The expression is versioned; future changes require a new migration.

```sh
python manage.py migrate knowledge
```
Set both flags in local PostgreSQL web and worker environments:
```dotenv
OPSHUB_RAG_BM25_ENABLED=1
OPSHUB_RAG_LEXICAL_INDEX_ENABLED=1
```
Restart processes. Defaults remain off. SQLite and hosted deployments
cannot enable this feature. Turn off only the lexical-index flag to return
to substring candidate retrieval without dropping the index.

This searches across all eligible documents using GIN, not just a
recency-selected subset. It uses the first 16 weighted query terms,
parameterized plainto_tsquery per term, OR union, ts_rank with title weight,
and deterministic document-ID tie breaks; top 80 documents are passed to
the existing Markdown chunker, BM25 and hybrid RRF. No user-controlled
SQL or tsquery syntax. A three-second SQL query timeout is set locally,
without extending a shorter existing timeout. Missing/invalid index or
query failures fail explicitly rather than silently claim indexed retrieval.
GIN availability does not guarantee planner use for every query (small
tables or broad matches may favor sequential scans).

Important coverage bounds: only active documents with at most 262144
UTF-8 bytes of content are indexed, to bound vector construction and SQL
materialization. Larger documents remain reachable via valid Chroma chunks;
there is no full large-document lexical coverage yet. Corpus-wide *candidate
search* over eligible documents is implemented, not global BM25 IDF,
chunk-level posting lists, or language-specific stemming. Metadata in
front matter is searchable as body text; separate JSON metadata fields
are not indexed. Persian letter/digit normalization and identifier component
splitting are supported, but normalization is not identical to Python
tokenization. The existing lexical relevance gate, per-document cap,
vector revision check and SQL archive gate remain. Recall and latency
must be measured with real labeled data.

Compare both configurations on the same isolated stable corpus:
```sh
python manage.py evaluate_rag /private/rag-cases.json --k 5 --repeats 3 > baseline.json
python manage.py evaluate_rag /private/rag-cases.json --k 5 --repeats 3 --indexed > indexed.json
```
Both reports compare legacy against BM25; the second uses indexed candidates
only for BM25. The report records indexed_bm25_requested and each retrieval
response identifies the lexical candidate backend. Evaluation deliberately
overrides the runtime flag in both directions. Run with --include-vector
only when comparing identical provisioned vector state. No quality or
latency improvement is claimed before actual benchmarks.

CI tests real PostgreSQL GIN index existence/planner eligibility, multilingual
matching, update/delete/archive visibility, rollback, large-document exclusion,
deterministic retrieval and indexed evaluation. SQLite tests cover default
compatibility and explicit unsupported-backend errors. No live Chroma or
production performance validation is included.


## 8.5.4 — optional local Cross-Encoder reranking

Install requirements-reranker.txt into the Python runtime that performs
retrieval. Provision a reviewed, pinned, local single-output CrossEncoder
model with safetensors weights, e.g. a suitable multilingual relevance
model after license and language coverage review. No model is bundled.
Do not use untrusted model directories, custom code, or pickled weights.
The default image does not install these optional heavy dependencies.
For containers build a derived image with the extra requirements and mount
the model read-only at the configured path; do not bake secrets into it.

```sh
python -m pip install -r requirements-reranker.txt
```
```dotenv
OPSHUB_RAG_BM25_ENABLED=1
OPSHUB_RAG_RERANK_ENABLED=1
OPSHUB_RAG_RERANK_MODEL_DIR=/opt/opshub/models/relevance
```
Local installations only. GIN is optional. Restart after configuration.
With the flag off, the existing hybrid path is unchanged. The lexical
gate, document visibility, vector revision validation, chunk deduplication
and two-chunks-per-document cap remain in force. After BM25/RRF, rerank
a diverse prefix of up to max(24, requested limit), capped at 50 chunks,
then keep the original tail. Stable ties preserve hybrid order. No new
documents are introduced and no extra LLM inference is made. A scalar
cross-encoder score is a ranking signal, not a probability of root cause.

A fresh CPU subprocess per call loads the locally provisioned model and
scores query/passage pairs, batch 4, max sequence 384 tokens, query 2048
characters, passage 4096 characters. The parent uses a 25-second subprocess
timeout, one concurrent reranker per application process, a fixed entry
point and a minimal environment (no Django/DB/provider credentials);
the worker sets offline/local-files-only flags and disables remote code.
These are not a sandbox. Restrict egress, filesystem access, CPU and memory
at deployment; review and pin model artifacts and dependencies. A fresh
model load per call incurs overhead; actual latency and memory requirements
must be measured before enabling. The timeout does not include all prior
retrieval or OS process creation; a Celery hard kill may interrupt cleanup.
Do not enable on a tight worker budget without acceptance testing.

Missing dependencies/model, invalid scores, busy worker, or timeout retain
the exact original BM25/RRF order. The response includes reranking status
(applied, no_candidates, unavailable, busy), scored count, elapsed ms,
and per-result rerank_score/rerank_rank for scored chunks.
Hosted mode is not supported. No migration, index rebuild, remote service
or automatic model download. The old retrieval algorithm remains default.

```sh
python manage.py evaluate_rag /private/rag-cases.json --k 5 --repeats 3 --rerank > rerank.json
```
Optionally add --indexed and --include-vector. The report adds a third
cross_encoder strategy and paired cross_encoder_minus_bm25 metrics on
the same cases, with both strategies using the same candidate settings.
A fallback (busy/unavailable) counts as evaluation failure, not a successful
reranker score; no_candidates is a valid empty result. Existing baseline
metrics remain. The report includes cold model loading in latency.
Model quality, multilingual accuracy and real serving capacity are
unverified until evaluated on a reviewed model and actual labeled corpus.

CI also loads a tiny randomly initialized BERT relevance model saved locally
as safetensors in the optional CPU smoke job; it tests real inference and
scalar output without downloading pretrained weights. Synthetic weights
cannot establish relevance quality.


## 8.5.5 — bounded bilingual query expansion

Optional local BM25 extension, disabled by default. No dependencies, schema
migration, model call, translation service, or new network endpoint.
```dotenv
OPSHUB_RAG_BM25_ENABLED=1
OPSHUB_RAG_QUERY_EXPANSION_ENABLED=1
```
Restart web/worker processes. Can be combined with GIN and cross-encoder.
The original query and its direct/synonym term weights remain unchanged.
A versioned curated set of ten DevOps concept groups recognizes exact
normalized token phrases in English and Persian (OOM, crash loops, image
pull, disk pressure, connection refused, HTTP 503/504, build failures,
rollback and latency). Add at most eight new terms at weight 0.35, subject
to the existing 64-term bound. Explicit negation markers conservatively
skip expansion. This is dictionary-based search assistance, not semantic
translation, LLM rewriting, negation understanding, or evidence of cause.
Only the fixed aliases can enter the extra vector query. No user-supplied
instructions are interpreted by the expansion module.

Both SQL candidate backends use the same expanded weighted terms; their
existing 16-term prefilter cap may omit low-weight aliases for long queries.
Original Chroma retrieval remains unchanged; one additional bounded alias
query uses the existing filtered/unfiltered retrieval path (at most 40
results per branch). Alias-only vector candidates do not get a comparable
distance/rank boost: distances from different queries are not comparable.
All vector candidates pass the same SQL visibility/revision gate before
fusion; BM25 canonical deduplication, lexical relevance gate, SQL precedence,
and output cap remain. Cross-encoder, if enabled, receives the original
query. The response records expansion status, alias count and variant count,
not the rewritten query or raw search terms in new metadata. The existing
matched_terms field remains. Vector query failures follow existing fallback
behavior. No guarantee of full translation or better recall; aliases can
introduce false positives. Evaluate before enabling.

```sh
python manage.py evaluate_rag /private/rag-cases.json --k 5 --repeats 3 --expand > expanded.json
```
The expanded strategy compares with BM25 under identical candidate
backend settings, with reranking off for both, even when runtime flags are
enabled. --rerank can add a separate cross_encoder strategy; it does not
combine reranking and expansion in the benchmark. Report includes paired
expanded_minus_bm25 metrics, latency and negative abstention. --indexed
and --include-vector are optional as before. Tests exercise actual SQL
retrieval, curated bilingual aliases, negation/bounds, vector candidate
deduplication and revision checks with mocked Chroma, and evaluation.
No production dataset or live vector quality benchmark is supplied.


## 8.5.6 — bounded neighboring runbook context

Optional local BM25 extension after ranking, without changing existing
chunk identities, embeddings or scores. Set OPSHUB_RAG_BM25_ENABLED=1
and OPSHUB_RAG_CONTEXTUAL_ENABLED=1 in the runtime and restart. Default
off. No migration, new dependencies, LLM summarization or reindex needed.

For at most 12 ranked anchors from 8 active documents, reload current SQL
text (max 262144 characters per document), reconstruct the existing
Markdown chunks and compare the selected anchor's exact body to the
current chunk. For Chroma-only anchors additionally require the current
vector revision, or matching unversioned legacy state. Missing, oversized,
changed, archived or unverifiable documents receive no extra context.
This supplements the existing visibility and revision checks but does not
make the entire cross-store read atomic. SQL-matching anchors can still
be affected by a concurrent update after the read.

Attach immediate previous/next chunks within the same section instance
of the existing Markdown parser. Do not duplicate any selected anchor or already included
neighbor. Each whole neighbor must fit 1200 characters and the combined
neighbor text budget is 3600 characters. Oversized neighbors are skipped,
not cut through a code block. Repeated identical headings in distinct sections do not share context.
This is local neighbor expansion, not a complete parent-child tree index,
semantic contextual embeddings, or generated document summaries.

Result ordering, anchor text, scores, and document limit are unchanged.
Each enriched result adds a context object with document ID, anchor
chunk, exact anchor SHA-256, and neighbor chunk numbers/text/SHA-256.
The response contextual_retrieval metadata reports counts and skip
reasons. Hashes identify exact returned chunk bodies, not signed
citations or a verification of factual accuracy. The existing diagnostic
prompt appends labeled ranked anchors and neighbors after its ordinary
compaction budget, with a separate maximum 7200-character content budget
(three anchors at 1200 each plus 3600 neighbor characters), plus labels.
This material remains untrusted reference material, not telemetry or
permission to execute. The trace includes only the contextual metadata
counts, not new neighbor text. Other clients can use context separately.

Existing document-level evaluate_rag metrics cannot establish the benefit
of added neighboring text. Evaluation explicitly disables this extension
to preserve comparable ranking baselines; context relevance and answer
faithfulness require separately labeled chunk/answer evaluation. Tests
cover matching and stale anchors, revision and archive gates, budget and
duplicate suppression, SQL retrieval and diagnostic prompt integration.
Production answer quality and latency remain unmeasured.


## 8.5.7 — verified historical incident outcomes

An opt-in, local, read-only case memory over the existing authoritative
workflow ledger. No separate memory database, vector writes, new model,
migration or model training. Enable only with the local controlled Django
workflow and recovery verification:
```dotenv
OPSHUB_RAG_INCIDENT_MEMORY_ENABLED=1
```
Requires OPSHUB_DJANGO_UI_ENABLED, OPSHUB_CONTROLLED_WORKFLOW_ENABLED and
OPSHUB_RECOVERY_VERIFICATION_ENABLED, all enabled. Restart runtime processes.
No effect on ordinary chat, hosted or unlinked analysis.

Only incident-linked AI Lab jobs owned by an authorized workflow proposer
can retrieve memory. Exact incident ID, source/resource/fingerprint and
severity, strictly earlier occurrence count, 90-day verification window,
up to 50 recent terminal events inspected and 3 cases returned. No
cross-owner, cross-resource or fuzzy similarity search. A case must be
a schema-2 independently passed plan with a matching digest, successful
diagnostic snapshot, unchanged valid current policy, matching approval and
manual-report chain and recorded recovered status with three ordered
post-report observations spanning the stability window and fresh at pass
time. Failed plans, unverified, same occurrence, missing recovery records,
tampered snapshots and expired history are not positive memory. This
validates the stored ledger, not a cryptographically immutable audit log.

Only plan ID, earlier occurrence count, verification timestamp, outcome
enum and validated catalog action kinds are projected. No raw evidence,
notes, root-cause hypotheses, rationale, parameters, commands or identities.
The model sees this as a separate historical reference packet after
ordinary prompt compaction. The same projection is saved with the job
and shown in its permission-gated detail page. It records a snapshot at
analysis time, not a continuously updated verdict. Recovery cannot establish
causation or that individual recorded manual actions were executed.
No history authorizes a current change or bypasses existing workflow checks.
No current recovery is inferred. Existing feedback ranking remains separate.

This is exact recurrence retrieval, not general similar-incident retrieval,
verified root-cause extraction, autonomous learning or a knowledge graph.
Historical failures are excluded from positive memory, not used as a
negative training set. Production utility, answer quality and recall
require labeled recurrence evaluations. Document-level evaluate_rag
does not evaluate incident memory. Tests use the real workflow, recovery
telemetry and independently recorded pass, owner and occurrence isolation,
integrity/policy checks and diagnostic integration.


## 8.5.8 — declared dependency graph retrieval

Initial GraphRAG increment: a versioned, deployment-owned directed
dependency graph, exact incident-source/resource matching, bounded upstream
BFS, and lexical retrieval within explicitly linked runbooks. No external
graph database, migration, automatic discovery or model-generated graph.
Not a live service topology, global GraphRAG index or causal inference.

Enable only on local controlled Django AI Lab:
```dotenv
OPSHUB_RAG_GRAPH_ENABLED=1
OPSHUB_RAG_GRAPH_JSON={"version":1,"nodes":[{"id":"api","source":"docker","resource":"api","document_ids":[42]},{"id":"db","source":"docker","resource":"postgres","document_ids":[57]}],"edges":[{"from":"api","to":"db","relation":"depends_on"}]}
```
Example IDs/resources are placeholders. Set OPSHUB_DJANGO_UI_ENABLED=1
and OPSHUB_CONTROLLED_WORKFLOW_ENABLED=1. Restart processes.
The operator must curate and review actual dependency directions and
document bindings. Use non-sensitive aliases as node IDs. Config is
validated on retrieval; malformed configuration fails the analysis rather
than inventing links. Hosted and unlinked jobs are excluded. Caller
must own the diagnostic job, be an authorized workflow proposer and
hold explicit knowledge-document, knowledge-collection and incident
view permissions. No cross-owner historical jobs, other incidents'
reports or raw telemetry are queried. Related resource names are not
projected; only declared node aliases and edges.

Limits: 64 KiB configuration, 100 nodes, 200 edges, 8 document bindings
per node; no duplicate identities, dangling edges or self-edges.
Traverse outgoing depends_on links only, max two hops and 12 nodes,
cycle-safe, deterministic shortest discovery path. Output is the
bounded BFS tree, not every edge in the full graph. Consider up to
12 linked active documents (max 262144 characters each). Current SQL
archive/collection visibility is checked. Require a direct non-generic
query/title token match in the actual chunk body; choose one best whole
chunk per document (max 1200 chars), top three by matched-term count,
hop distance and stable IDs. No model inference, graph-side embedding
or additional vector queries. The regular RAG ranks and evidence
remain unchanged. This simple lexical gate can still miss relevant
documents or include false matches; there is no claim of improved
retrieval accuracy.

Separate prompt packet includes the bounded graph and linked reference
passages, explicitly not observed telemetry or authorization. The
job result stores aliases, edges, document/chunk IDs, paths and
SHA-256 digests, not copies of linked passages. The existing model
report can paraphrase references as with ordinary RAG. Current SQL
visibility is not a cross-store transaction, and saved job metadata
is a historical snapshot. No automatic action, root-cause inference,
failure propagation, current health claim, or graph updates.
Evaluation of graph-linked references and causal accuracy is a separate
task; existing document-level evaluate_rag is unchanged. No production
topology or labeled graph benchmark supplied.
