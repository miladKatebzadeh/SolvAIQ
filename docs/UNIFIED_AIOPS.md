# Unified AIOps — Phase 10.1: signal contract

A local read-only projection of existing incident events and DockerBaseline
positive ML observations. No new database table, migration, dependency,
automatic incident creation, notification or remediation. No producer or
collector writes changed. The management command is explicitly invoked:
```sh
python manage.py preview_signals --source docker --resource web --hours 24
python manage.py preview_signals --hours 6
```
The JSON envelope contains schema_version=1, generated_at (UTC), signals,
coverage and an interpretation note. Each signal contains a SHA-256 ID,
source/resource, kind, producer, category, metric/unit (null where not
applicable), observed_at and expires_at (UTC or null for historical events),
fixed provenance and typed values. execution_authorized is always false.
ID is deterministic for the same event or baseline lifetime/observation,
kind and metric, not a signature or a persistent deduplication ledger.
Producer identifiers denote the initial projection contract, not a trained
model artifact hash. Signals remain distinct; no cross-model score comparison.

| Kind | Category | Values |
|---|---|---|
| incident_event | observed_event | event_type |
| z_score, ewma | detector | signed score, threshold, metric value |
| isolation_forest | detector | score, threshold |
| predictive_threshold | prediction | latest, predicted, limit, horizon_seconds, crossing_at |
| input_drift | distribution_shift | KS score, threshold, mean_change |

Incident events: created/occurrence/reopened only, most recent 100, 1–168
hour window, optional exact source/resource scope. Current incident source
and resource are used for historical event attribution; no current state,
root cause, raw metadata, description or event payload included. Incident
event time is database recording time, not necessarily failure start.
No handoff or resolution events, no invented severity.

ML: only enabled channels, up to 50 baseline rows in latest Docker fleet
heartbeat, strict 5 minute freshness from observation, a matching unique
running DockerMetric with same timestamp and restart count, positive finite
typed detector results. No raw identity, history, logs or arbitrary result
fields exported; lifetime SHA-256 is an opaque correlator. DockerMetric
does not store container ID; matching restart count/timestamp does not
prove identity. Prediction must be active, unexpired and match the current
configured threshold and horizon. Pending predictions excluded. Expiry is
the earlier of the producer expiry and freshness cap. The five-minute age
limit is an initial conservative policy, not a measured SLO. Disabled,
warming, stale, normal or malformed channels emit no positive signal.
Absence never proves normal operation. Coverage exposes bounded result
truncation and snapshot availability, not complete per-channel health.

This command is for trusted local operators and is rejected in hosted
mode. Exact names and IDs remain sensitive. It is not an HTTP API or
tenant ACL. No LLM warmup or collector startup for this command. Reads are
not one atomic cross-table snapshot, especially during collection;
a later phase must revalidate freshness/identity before materializing or
acting on a signal. The database may scan more rows than returned.
No MCP, RAG, Drain3 or clustering outputs are projected yet; those are
reference/enrichment channels rather than new positive detector events.
Tests exercise schema/ID stability, projections, freshness and scope,
feature flags, predictive expiry/config, redaction and read-only behavior
on SQLite and PostgreSQL. No production throughput or alert quality
claims. Next phase: durable idempotent signal lifecycle and explicitly
gated ML-to-Incident integration with independent review.


## 10.2 — durable, explicitly reviewed ML advisories

Apply the incidents migration (0003_ml_signal_record). Local controlled
workflow and Django UI required; set OPSHUB_ML_INCIDENT_ENABLED=1.
Statistical collection must be enabled to capture new signals. The feature
defaults off and never schedules promotion. No new package or service.
Run from a trusted local shell with the same runtime configuration:

```sh
python manage.py migrate
python manage.py manage_ml_signals capture --resource web
python manage.py manage_ml_signals list --resource web
python manage.py manage_ml_signals review SIGNAL_SHA256 --promote
# Or dismiss (including an expired pending signal):
python manage.py manage_ml_signals review SIGNAL_SHA256 --dismiss
python manage.py manage_ml_signals close INCIDENT_ID --confirm
```

Capture stores only the positive typed ML snapshots produced by 10.1,
not historical incident events, logs or histories. Stable primary keys
make repeated capture idempotent; conflicting content for an existing ID
is rejected. Pending/promoted/dismissed decisions are constrained in SQL.
Expiry is derived at read time for pending records; no expiry background
task. The list is bounded to 100 latest records. Capture is bounded by
the preview's fleet limit. There is no automatic retention or cleanup
yet; monitor database growth and design an explicit retention policy.

Promotion requires an explicit operator action on one captured ID, a
matching current producer snapshot and configuration, current fleet
heartbeat, unique running DockerMetric, unchanged restart count and
nonexpired observation. PostgreSQL locks metric, heartbeat and baseline
in normal collector write order, plus signal and incident rows. SQLite
is supported for single-writer local testing, not concurrent production
review. The collector still lacks a full DockerMetric container ID
binding; this remains a bounded verification of persisted observations,
not a live provider check. Prediction and detection use separate advisory
fingerprints per exact resource and container lifetime; drift is recorded
but not promotable. Duplicate decisions return the original result, and
additional reviewed observations link to the same open advisory without
incrementing occurrence count or overwriting operator state. Closed
advisories never automatically reopen (even new signals of the same
lifetime/category); a new container lifetime uses a new identity.
No normal incident is overwritten. Advisories are low severity and
explicitly not confirmed failures. Closure is administrative, not proof
of recovery. Existing workflow proposal eligibility rejects ML advisories
even if the feature flag is later turned off. No model, automatic
remediation, provider mutation, notifications or new HTTP endpoint.

Shell access is the authority for this increment; the fixed event actor
local-signal-operator is not an authenticated individual identity.
Use OS audit controls; do not expose the commands to model/tool execution.
A later authenticated UI review can add individual attribution. Snapshot
rows are protected from accidental incident deletion; they are not
cryptographically immutable against privileged DB writers. No production
deployment or quality measurement. Next: read-only correlation across
typed observations with independent evidence and explicit provenance.


## 10.3 — typed temporal and dependency correlation

Read-only local operator command requiring the enabled controlled ML review
configuration from 10.2. No new migration, dependency, schedule or write.
Choose exactly one anchor: actual created/occurrence/reopened incident event,
or a captured pending/promoted ML signal. Dismissed and invalid snapshots
cannot anchor or contribute. ML advisory events are excluded using both
the metadata marker and durable relation to avoid counting a promotion
as independent observed evidence.

```sh
python manage.py correlate_signals --event-id 123 --seconds 300
python manage.py correlate_signals --signal-id SIGNAL_SHA256 --seconds 300
python manage.py correlate_signals --event-id 123 --include-dependencies
```

Use exact source/resource identity. The inclusive lookback ends at the
anchor's observation time (database recording time for incident events);
later observations are excluded, even if currently visible. Simultaneous
observations may match, but do not establish ordering or causation.
The default scope is the same resource. With --include-dependencies and
the existing enabled declared graph, walk outgoing depends_on paths only,
max two hops and 12 nodes including the root. No reverse traversal,
fuzzy identities or inferred links. Return current graph mapping status,
paths and fanout truncation. Unmapped roots retain same-resource results.

Per resource examine at most 10 event and 10 captured ML rows plus one
sentinel per channel; deterministic time/ID ordering, independent caps
and explicit truncation/skipped counts. Exclude the anchor itself. The
same ML lifetime/observation group identifies multiple detector channels
from one sample, not independent evidence. For ML anchors exclude other
lifetimes of the same resource; event records have no reliable container
lifetime binding. Each group reports event count, signal count and distinct
ML observation count, not confidence or an aggregate risk score.
Preserve event/signal provenance and time lag; no log bodies, arbitrary
snapshot values, raw model scores or incident text in the report. Validate
v1 identity and projected metadata against the row, not a cryptographic
signature or full detector recomputation.

This is retrospective association of stored signals, not live health.
Expired historical ML can be relevant historically; mark it explicitly.
Use the review state and declared graph at analysis time, not a reconstructed
point-in-time graph or review history. Capture after the anchor is allowed
for an earlier observation, but capture cannot be in the future relative
to analysis. No unpersisted producer outputs are collected. Results from
separate queries are not an atomic snapshot. Database scans may exceed
row caps. No automatic grouping into new incidents, notification,
suppression, scoring, diagnosis or remediation. No claim of causal
inference, production accuracy or performance. Next: advisory incident
prioritization using explicit policy, not learned causal confidence.


## 10.4 — explainable incident prioritization

Local read-only triage preview using the 10.2 feature/configuration gate.
No schema migration, scheduler, package, model, state change or API.
```sh
python manage.py prioritize_incidents
python manage.py prioritize_incidents --source docker --resource api
python manage.py prioritize_incidents --include-dependencies
```

Versioned policy incident_triage_v1 assigns base points critical=76,
high=51, medium=26, low=1. Within that severity tier only, add:
- 6 for a valid ledger update in the last five minutes.
- 2 per additional recorded lifetime occurrence, capped at 6.
- 6 for any current, captured, non-dismissed detector signal matching the
  fresh producer snapshot on the exact Docker resource (not proof of the
  incident cause or container lifetime; pending is not reviewed evidence).
- 2 per distinct declared upstream resource with an actual incident event
  within five minutes of analysis, capped at 6. This optional context
  requires an eligible recent event anchor and enabled dependency graph.

Total 1–100, maximum secondary 24; no lower severity outranks a higher
severity. These are policy points, not confidence percentages. Scores are
not trained, calibrated or a severity change. Old critical incidents retain
precedence; old ledger updates do not prove continuing failure. Prediction
and drift may appear as separate ML context but add no detector points.
Multiple algorithms/metrics from one sample add at most one bonus.
The ML check uses the bounded 10.1 fleet preview and 10.2 captured snapshots;
missing coverage is not evidence of normal behavior. No ML score comparisons.
Advisories (metadata marker OR durable relation) are returned separately,
unscored, even if a marker is removed or severity is changed. Closed
incidents are excluded. Only known source, active status and severity
enums are eligible. Exact optional filters.

Select at most 20 ordinary incidents by existing severity, descending
last_seen, then ID before computing scores; return a separate most-recent
20 advisories. Coverage flags truncation. Ranked order is guaranteed only
within this candidate pool, not global across a larger incident backlog.
Tie-break by recent ledger update, latest last_seen, then ID. Optional
dependency lookup reuses bounded 10.3 correlation for each eligible
incident and returns event IDs and paths, not inferred failure propagation.
No historical topology reconstruction or causal claim. Per-query caps are
not database scan limits; benchmark before frequent fleet-wide use.
Current reads are not an atomic snapshot. No raw scores, logs, title,
description or arbitrary payload copied. No automatic promotion, diagnosis
or authorization. No production policy calibration or throughput results.


## 10.5 — ML-aware controlled diagnostics

Opt-in, local controlled AI Lab only. Enable OPSHUB_ML_DIAGNOSTICS_ENABLED=1
in addition to the 10.2 configuration and restart web/diagnostic workers.
Statistical collection and explicit capture still required for current ML
signals. No migration, new dependency, capture schedule or extra model call.
The job must be incident-linked and owned by a current authorized workflow
proposer with incidents.view_incident and incidents.view_mlsignalrecord.
Existing job-detail ownership checks still apply to saved snapshots.
The service rechecks permission and incident occurrence/status before
sending the packet; this is not an atomic snapshot or lock across inference.

Current signals are captured pending/promoted snapshots revalidated against
the exact-resource fresh producer preview and configuration, not raw stored
scores. Filter out observations before incident first_seen. At most eight
typed signals with metric/unit, observation/expiry, review state, group
identity and validated values. Pending is unreviewed. Promoted is a reviewed
advisory, not confirmed failure. Same resource is not proof of a specific
container lifetime or incident cause. ML advisories receive only fresh
signals explicitly linked to that advisory; no priority or correlation.
Resolved/unavailable or changed scope receives an explicit status.

For normal incidents, compute the 10.4 per-incident score with the same
policy components, without global ranking or the fleet top-20 filter.
Optional graph context follows the existing graph setting. Use a recent
actual incident event belonging to this incident as anchor for up to six
preceding associations within the five-minute analysis window; preserve
path/lag/event IDs and separate historical ML groups. One representative
per ML observation group, no additional scores from historical ML. Missing
anchor means no correlation. Graph and review state are current, not
reconstructed historically. Report coverage and truncation; no raw logs,
titles, arbitrary JSON or identity strings in this packet. Max 12000
serialized characters; overflow is explicit, not cut JSON.

Append a separate ML AND TRIAGE CONTEXT section to the existing Ollama
prompt after normal compaction, preserving all original observed telemetry,
routing and RAG behavior. Laya routing and retrieval query are deliberately
unchanged; ML must not override verified failure family or drive tool
selection. Model instructions distinguish prediction, drift, observed
events, deviation and policy priority. Tool catalog is empty and
allow_remediation false when this context is supplied. Existing workflow
eligibility still rejects advisory plans. Persist the same bounded packet
in the job's diagnostic result and display the snapshot on its detail
page. Model may still produce incorrect hypotheses; current evidence and
independent review remain mandatory. No additional trace payload is sent
by this integration, but existing model response traces can paraphrase
context. No production answer-quality or latency evaluation yet.


## 10.6 — declared downstream blast radius

Optional read-only local analysis of potential exposure if the incident
resource becomes unavailable. Requires the controlled Django workflow,
OPSHUB_RAG_GRAPH_ENABLED=1 and an operator-curated OPSHUB_RAG_GRAPH_JSON
as in Advanced RAG 8.5.8. Enable OPSHUB_BLAST_RADIUS_ENABLED=1 and restart.
No migration, extra dependency, model call, provider action or schedule.

```sh
python manage.py analyze_blast_radius --incident-id 123
```

Exact active incident identity is mapped to the declared topology.
Unlike upstream diagnostic correlation, reverse the depends_on edges:
if API depends on DB, DB exposure includes API, not vice versa.
Deterministic shortest paths, visited-set cycle protection, one count
per reachable downstream node, excluding the root. Compute reachability
over the full configured graph (max 100 nodes/200 edges); show at most
12 downstream nodes within three hops with explicit omitted count.
Unmapped returns unknown, not zero. A mapped root with no declared
dependents is also unknown for actual isolation. SHA-256 identifies the
normalized declared topology and exact resource mapping; not a signature,
live inventory, historical graph snapshot or assurance of completeness.

For each returned node look up at most three current active incident ledger
records, exact source/resource, valid timestamps, excluding both ML advisory
marker and durable linked signals. Distinguish recent (last_seen within
five minutes), older, or no qualifying record. These are ledger states,
not provider checks or proof that the root caused the associated records.
No record does not mean healthy. Root advisory stays explicitly labeled.
No raw descriptions, logs, incident metadata or resource names from
the graph are included; aliases and incident IDs remain sensitive.
Queries are bounded in output but not database scans; reads are not atomic.

The CLI is for trusted local shell operators. Authorized incident-linked
AI Lab owners who are current workflow proposers with incident view
permission receive the same report as a server-generated snapshot on the
diagnostic detail page. Recheck permission and occurrence/status before
model invocation; the blast radius report is not sent to Ollama and is
not model-generated. Existing detail access checks apply. No cross-owner
job lookup. Existing policy and approval checks remain unchanged; this
report never substitutes for verified blast radius=1, never grants
permission, and does not automatically change severity, close incidents,
execute or block a plan. Dependency exposure requires human review.
No actual outage size, live topology discovery, counterfactual simulation,
causal inference or production benchmark. Tests cover direction, cycles,
fanout/depth, missing mapping, ledger/advisory separation, scope and UI.


## 10.7 — unified intelligence operator console

Enable OPSHUB_INTELLIGENCE_DASHBOARD_ENABLED=1 alongside local controlled
ML incident review (10.2). Apply incidents migration 0004 (decision_actor).
Open Unified intelligence from the Django operator navigation. Active staff
must hold incidents.view_incident and incidents.view_mlsignalrecord.
Exact source/resource filters, at most 20 ranked ordinary incidents,
20 separate advisories, 50 latest captured signals, and 10 incident-linked
diagnostic jobs belonging to the current user (requires add_diagnosticjob).
No automatic collection or model invocation on GET. Current typed values
are shown only when the captured snapshot still matches the producer.
Older/expired/dismissed signals retain ledger identity and review state,
not arbitrary JSON. Coverage/truncation shown; counts are not fleet totals.
Overview uses 10.4 without topology bonuses to bound work. Per-incident
detail invokes recent correlation and optional 10.6 exposure on demand,
never treats declared exposure as observed outage. Existing AI Lab and
incident detail links reuse their original authorization checks.

Explicit CSRF-protected POST capture requires add_mlsignalrecord and
enabled statistical collection; POST dismiss requires change_mlsignalrecord;
promotion additionally requires add_incident and change_incident.
Both require the view permissions and current active staff. The review
service re-reads the authenticated user's permissions and preserves all
10.2 row locks, current producer revalidation, deduplication, advisory-only
semantics and no-remediation guard. Capture and decisions require explicit
confirmation. Decisions record user:<database user ID> in decision_actor
and in new linked incident events. Existing CLI retains fixed local actor;
old reviewed rows with blank attribution are unknown, not backfilled.
Repeated identical decisions do not overwrite the original reviewer.
No new general audit API or arbitrary model tool. No automatic close,
reopen, scheduled capture, retention policy, or remediation from this page.
Administrative close remains a separate CLI operation.

This is a local permission-gated console, not a tenant ACL or production
benchmark. Snapshot reads are not atomic across tables; GET never
updates the ledger. Stored actor identifiers are not tamper-proof.
Topology and ML flags remain optional dependencies for their respective
panels. Disabled feature/hosted access rejected. Tests exercise access,
CSRF, review attribution, producer freshness, no writes on GET, own-job
isolation, advisory separation, filtering and detail views.


## 10.8 — retrospective end-to-end evaluation

Run on a stable local database copy with collectors, workers, users and
other writers stopped. Enable the existing local controlled ML incident
configuration. This command never starts collectors, calls Ollama, uses
providers, creates incidents, executes remediation, or mutates the ledger.

```sh
python manage.py evaluate_aiops /secure/path/labels.json
python manage.py evaluate_aiops /secure/path/labels.json --include-dependencies
```

Use independent incident ground truth, not SolvAIQ detections as labels.
UTF-8 JSON up to 1 MiB, 1–50 nonoverlapping windows per exact source/resource,
unique case IDs, timezone-aware ISO timestamps, 0 < window length <= 7 days,
all windows completed before analysis. Example (illustrative, not real data):

```json
{"version":1,"cases":[{"id":"outage-1","source":"docker","resource":"api","start":"2026-01-01T10:00:00Z","end":"2026-01-01T11:00:00Z","failure":true,"recovered_at":"2026-01-01T10:20:00Z","correlation_event_ids":null,"diagnostic_labels":[]},{"id":"normal-1","source":"docker","resource":"api","start":"2026-01-01T12:00:00Z","end":"2026-01-01T13:00:00Z","failure":false,"recovered_at":null,"correlation_event_ids":null,"diagnostic_labels":[]}]}
```

Positive window start is independently determined failure onset; negative
window has no known failure. Use exhaustive labels in that resource/window;
do not select only successful detections. End is exclusive. Eligible actual
incident created/occurrence/reopened events (not ML advisory events) in
the window count as detection; after labeled recovery they count only as
late events. MTTD uses earliest timely recording, only detected positive
windows. Misses are explicit FN, never zero latency. Precision, recall, F1
and FPR = FP/(FP+TN) are window-level, not per signal or fleet totals.
Recovery time is independent supplied restoration time; the
labeled_time_to_restore metric measures onset-to-restoration (MTTR for
these labeled cases), not observed execution duration or proof SolvAIQ
caused recovery. Also report detection-to-restoration, explicitly missing
recovery labels, counts, arithmetic mean and nearest-rank p50/p95/max.
Deduplication proxy: number of distinct timely incident IDs beyond one in
a detected positive window; multiple records or IDs may be legitimate
different faults, so this is not a verified duplicate rate.

Optional correlation_event_ids: null for unreviewed or list (including []
for independently labeled empty set) of up to 20 actual event IDs in
the preceding inclusive 300 seconds before the earliest timely detection,
excluding the anchor. If there is no detection, report no_anchor, not
perfect accuracy. Validate labeled events exist and are eligible; labels
can reference resources outside the configured graph. Score actual event
IDs only, micro precision/recall/F1, expose bounded/truncated evaluations.
Current declared topology/review state, not reconstructed historical graph.
ML signal association accuracy and causal accuracy are not evaluated.

Diagnostic latency: all jobs linked to timely detected incident IDs queued
inside the same window and at/after that incident's first qualifying event.
Queue time (created to started), run time (started to finished), end-to-end
(created to finished) include valid complete/failed jobs; detection to
successful completion requires complete and engine_status ok. Count
unfinished, invalid timing, failed and successful jobs separately.
Optional diagnostic_labels list of {job_id,report_sha256,correct} for
independently reviewed successful reports; boolean correct, one label per
job, max 20 per case. Use report_digest(job.result) from this module on
the frozen database to obtain the canonical sorted JSON SHA-256. This
binds the review to that report, not a proof of reviewer independence.
Accuracy = correct/reviewed; report unreviewed successful jobs. No LLM
judge or automatic verification of root cause.

Null ratios/distributions mean no denominator, not zero or perfection.
Caps: 100 actual event rows and 20 job rows per case; overflow aborts
rather than silently biasing metrics. Correlation keeps its existing
bounded output. Report dataset hash, case aliases, aggregate counts and
latencies, no raw reports, questions, resource names, logs or credentials.
Evaluation elapsed time measures this offline command, not live request
latency. Current ledger event identities may reflect later metadata edits.
Frozen copy requirement is operational, not enforced across queries;
concurrent writers invalidate results. No absolute promotion threshold,
production benchmark or measured improvement is claimed.
