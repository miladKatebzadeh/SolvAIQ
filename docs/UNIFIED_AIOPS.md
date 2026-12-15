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
