# Secure closed-loop remediation

## 12.1 — single-use action authorization rehearsal

This increment is a simulation-only authorization boundary, not an actual
restart executor. Existing manual workflow and legacy execution restrictions
are unchanged. No provider connection, tool invocation, shell, Celery
dispatch, rollback or recovery verification is performed. There is no
setting to enable live execution through this code.

Apply dashboard migration 0009 and set OPSHUB_REMEDIATION_REHEARSAL_ENABLED=1
in the local controlled Django workflow. Default off; hosted forbidden.
Configure deployment-owned OPSHUB_REMEDIATION_REHEARSAL_TARGETS JSON:
{"docker":{"api":{"environment":"staging","container_id":"<exact 64 lowercase hex ID>"}}}
Use a real inventory value in local configuration, not a name, prefix,
URL or browser/model-supplied identifier. Inventory is bounded to 100
entries/64 KiB; duplicate keys and container IDs rejected. This is static
binding only, not live container identity or verified topology.

Existing owner requires proposer permissions/group plus
dashboard.run_remediationrehearsal. Independent existing manual approver
requires reviewer permission/group plus dashboard.review_remediationrehearsal.
No role is assigned automatically. Only a fresh approved schema-2 plan
with exactly one restart_container action, empty parameters, known
development/staging policy, radius one and existing rollback policy is
eligible. ML advisories are excluded by eligible(). Revalidate current
incident occurrence, job, policy, digest, approval and both users.
Manual approval alone never grants even a simulation. On the plan detail
page the same independent reviewer explicitly grants one rehearsal for
the displayed static target; owner explicitly consumes it. Separate
CSRF-protected POST, current revision, expiry at most five minutes and
no later than manual approval. One grant per plan (even expired/consumed).
Recreate a fresh plan for a new attempt; repeated clicks are rejected.
No change to plan state, incident, existing recovery check or manual
authorization. No automatic retries. Revoked/changed scope, policy,
inventory binding, permissions, expiry or disabled feature blocks use.
Existing manual start/cancel/expiry invalidates eligibility.
The receipt explicitly records provider_called, target_verified,
recovery_verified and execution_authorized false. SQL row locks and
one-to-one constraints serialize grant/consume in PostgreSQL; SQLite is
for single-writer local evaluation. Audit records and receipt commit
atomically. Audit is not tamper-proof against database administrators.
Feature flag is a process configuration gate, not a distributed emergency stop.
No live provider action is possible even if it is enabled.

Next increment: isolated typed provider preflight, exact live identity
binding and freshness, dedicated least-privilege executor, separate
live approval (never reuse a rehearsal receipt), durable at-most-once
dispatch with uncertain outcome reconciliation and emergency stop.
A container restart is not generally reversible; do not claim automatic
rollback without a separately verified compensating operation. Before
live action, isolate legacy execution, secure credentials, test on an
explicit disposable non-production target and independently verify recovery.


## 12.2 — one-shot live target preflight

Apply dashboard migration 0010. Enable OPSHUB_REMEDIATION_PREFLIGHT_ENABLED=1
only with local controlled rehearsal enabled. Configure a dedicated HTTPS
origin (no path, credentials in URL, redirect or HTTP) using
OPSHUB_REMEDIATION_PREFLIGHT_URL, dedicated bearer token via
OPSHUB_REMEDIATION_PREFLIGHT_TOKEN, and optional trusted CA file via
OPSHUB_REMEDIATION_PREFLIGHT_CA_FILE. Do not use a general Docker API
credential or the legacy Docker socket/proxy. Deployment must enforce
read-only GET /containers/<exact allowed full ID>/json at the proxy,
deny all other paths/methods, restrict egress and DNS, and protect secrets.
This code does not provision or verify the proxy's ACL, DNS or actual
environment; labels are deployment assertions, not isolation guarantees.

The owner must additionally hold dashboard.run_remediationpreflight.
Current independent approval and rehearsal permissions, plan policy,
scope, digest, static inventory and completed simulation receipt must
all still match. Only one explicit CSRF-protected owner POST per rehearsal.
No GET page-load I/O. No automatic retry, even on failure or crash.
Commit a durable attempt before making the network read, release SQL locks
during I/O, then re-lock and recheck scope, configuration, permissions and
freshness before saving the bounded result. If invalidated during I/O,
discard observation. Interrupted started records stay consumed. A fresh
plan is required to try again. Concurrent cancellation/revocation can
occur during a read; this is not a distributed authorization lock.

The fixed GET uses TLS verification, no redirects, no environment proxies,
3s connect/read timeouts, 1 MiB response cap and cooperative 8s elapsed
budget (not a hard whole-request deadline, DNS/read stalls may overrun).
Validate exact full ID and name, environment label
com.opshub.environment equal to inventory and opt-in label
com.opshub.remediation=enabled. Only stable running or exited state
with consistent flags, bounded restart count and known optional health
state is accepted. This is an observation, not readiness to restart.
Store only typed status/running/restart count/health and match flags;
no raw inspect data, logs, token, URL or environment variables. Revision
binds proxy origin and CA path, not secret contents (token rotation is
allowed). Freshness at most 60s from claim and no later than rehearsal
and manual approval expiry. Stale or invalidated snapshots cannot be
presented as fresh. No provider change, live action grant, automated
recovery, plan transition or rollback. The existing rehearsal receipt
remains simulation-only. Audit records start and final status, not
provider contents. Tests use mocked transport; no actual target or
read-only proxy deployment has been tested.


## 12.3 — restricted live restart dispatch client

This increment implements the Django live-authorization and dispatch side of
a deliberately narrow HTTPS gateway contract. It does NOT implement or deploy
the gateway server. Do not enable it until the independently secured gateway,
legacy credential isolation, emergency stop, and disposable-target acceptance
are in place. No provider was called in development. Default off; local
controlled workflow and PostgreSQL required, with recovery verification enabled.
Migration 0011. New permissions review_remediationdispatch (existing approver)
and run_remediationdispatch (existing owner); not assigned automatically.

The read-only preflight now requires Docker State.StartedAt (strict UTC
timestamp) to bind the observed lifetime. Existing preflight receipts without
that field cannot authorize dispatch. Only exited or explicitly unhealthy
running targets qualify, with exact full ID, name, non-production environment,
opt-in labels and consistent current state. The existing policy, approval,
permissions, scope, simulation, freshness and snapshot checks still apply.
Separate explicit live grant by the independent approver, then separate
confirmed owner POST, expires in at most 30 seconds and never beyond the
inspection expiry. GET does not submit. No LLM or scheduler dispatch.

The separately deployed HTTPS gateway origin and dedicated token are configured
with OPSHUB_REMEDIATION_GATEWAY_URL, OPSHUB_REMEDIATION_GATEWAY_TOKEN and
optional OPSHUB_REMEDIATION_GATEWAY_CA_FILE. Must differ from inspection origin
and credential. No arbitrary URL, redirect, provider command, shell or Docker
socket. Enabling the feature is not a guarantee the gateway is safe.

Contract: POST /v1/restart with Authorization Bearer, Idempotency-Key UUID,
JSON object {version:1, request_id, target, expected_observation, expires_at}.
Target is the deployment-bound Docker full ID, exact resource, kind and
environment. Observation is the strict bounded preflight projection.
Gateway must independently authenticate and authorize the exact allowlisted
non-production target on the same daemon as inspection; enforce its own
global stop, deadline and durable idempotency by request ID before mutation;
reject replay, mismatched state/lifetime, labels, identity or policy; serialize
per-target operations and perform only the fixed restart. Do not trust a
client-provided environment label alone. Gateway must retain outcome records
for later independent reconciliation. This client cannot verify those
server-side guarantees. Deployment must prevent general-purpose credentials,
arbitrary egress and access to production. No generic Docker API proxy is
sufficient. The only recognized reply is HTTP 202 with exactly
{request_id: <matching UUID>, status: "accepted"}.
Acknowledged means gateway accepted the request, NOT restart success or health.
Any other response/transport failure is unknown, never safe to retry.
Timeouts are 3s connect/read and cooperative 8s budget, not a hard deadline.

Before outbound I/O commit a claim and audit atomically; move plan to existing
manual state to prevent repeat start, with explicit claim note, not a proof of
execution. Release DB locks before network. No automatic retry even after
crash, timeout or cancellation; claim remains consumed. Database conditional
unique constraints permanently fence claimed resource names and full IDs
across plans until a future explicit reconciliation/release feature. This is
intentionally conservative; do not delete receipts to bypass fences. One
claim per plan/preflight. No claim of exactly-once provider execution.
Process configuration and permission checks cannot prevent a race with
revocation/cancellation after commit; gateway enforcement is essential.
Manual out-of-band actions and other legacy paths are not fenced by this
client. Cancellation is not a stop or rollback. Unknown/claimed attempts
cannot submit a normal outcome or pass verification; acknowledged attempts
still require human outcome and existing recovery verification. No automatic
incident resolution, retry, rollback, or reconciliation. The request status
and ID remain visible to participants even if feature is disabled.
No integration with an actual gateway, credentials, Docker daemon or
production target tested. Tests use mock HTTP and PostgreSQL concurrency.
