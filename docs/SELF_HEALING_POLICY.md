# Phase 12.7 — Policy-based self-healing (human-gated)

Opt-in, default off. This engine automatically evaluates configured Docker
incidents using stored collector evidence, current diagnostic jobs and exact
deployment-owned policy. It never creates a plan, grants approval, submits a
restart, retries an action, changes a setting, calls an AI model or releases
a target fence. It adds a restrictive gate to the existing secure live grant
and claim path when enabled, not an alternative execution path.

Example deployment-owned environment configuration (illustrative only):

    OPSHUB_HEALING_POLICY_ENABLED=1
    OPSHUB_HEALING_POLICY={"docker":{"api":{"min_score":90,"cooldown_minutes":30,"daily_budget":2,"failure_limit":1}}}

Keep live execution off. The existing workflow policy and rehearsal inventory
must independently authorize the exact non-production resource and container,
blast radius one, and documented manual compensation/stop conditions. No
production, ML-only signal, unconfigured resource, stale incident, missing
diagnostic, missing collector heartbeat, wrong identity, OOM, healthy state,
or telemetry/preflight disagreement is eligible. Only the exact container
not-running and health-check incident fingerprints are supported.

Evidence score is deterministic corroboration, not calibrated confidence:
75 points for fresh identity-bound unhealthy/exited inspect evidence with
collector heartbeat and matching incident fingerprint; 15 for a current
eligible diagnostic from a still-authorized operator; 10 for recurrence
(count >= 2). The first two are mandatory; threshold 90–100. A score does
not establish root cause, safety or recovery. All candidates require human
review, existing independent approvals, rehearsal, current live preflight,
stop checks and permanent fences. Grant revision binds the policy and target;
the same decision is recalculated at claim rather than trusting a prior
worker assessment. Any policy change invalidates an old bound grant.

The budget counts all secure claims in the last 24 hours (including unknown
outcomes), globally across resources; the candidate's configured cap applies.
Cooldown counts resource or exact container claims. The existing permanent
fence is stricter than cooldown and is not released. Unknown or unfinished
claims anywhere open the circuit indefinitely pending separately designed
reconciliation; recent failed/cancelled plans and escalation rows also count
against the configured failure limit. This is conservative, not automated
breaker reset. Global stop locking already serializes secure grant/claim
transactions, so parallel claims cannot overspend a budget. The policy
does not cover legacy/manual actions, external actors, or the separate local
configuration restore workflow. Disabling the optional policy restores the
previous secure workflow; existing policy-bound grants become invalid.

A dedicated bounded Celery maintenance task (60-second cadence) evaluates at
most 50 exact fingerprints (25 configured resources, two incident conditions).
Latest assessment per incident is persisted, material decision changes audit
logged; no raw AI text or raw inspect/credentials stored. Dashboard list needs
view_healing_policy permission; current advisory assessment is displayed on
already-authorized plan detail. No evaluation schedule for local diagnostic
backend; synchronous grant/claim evaluation still applies. Historical rows
are not current authorization. Migration 0016 adds assessment storage.

Tests cover policy parsing, evidence freshness/identity, stop, threshold,
diagnostic eligibility, scheduled deduplication, permissions, policy change,
claim recheck and unresolved-outcome breaker. No real provider mutation.
Production enablement, calibrated model confidence, autonomous action creation,
gateway deployment and full fault-injection end-to-end verification are not
included. Proceed to phase 12.8 with live execution disabled.
