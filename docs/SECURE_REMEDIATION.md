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
