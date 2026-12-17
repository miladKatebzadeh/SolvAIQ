# Phase 12.5a — controlled failure handoff for restart

Restart is not reversible: SolvAIQ cannot restore process memory, connections
or prior lifetime by issuing another restart. This increment therefore adds
a durable failure escalation, **not a rollback executor**. No inverse command,
arbitrary shell, provider access, second restart, automatic retry, incident
closure or release of the permanent target fence is introduced.

The existing periodic workflow verification task sweeps a bounded number of
claimed dispatches after checking recovery. It creates one immutable failure
snapshot per dispatch for unknown outcomes, unresolved claims after a two-minute
grace beyond grant expiry, cancelled claimed plans, failed verification,
missing recovery checks or terminal recovery failure (expired, recurrence,
invalid evidence). Transient unhealthy or missing evidence is not immediately
terminal. An unresolved claim is not proof that a gateway call has ended.

The incident/plan/dispatch locks and unique one-to-one relation serialize
sweeps. Audit records capture the revision and reason, not free-text commands.
The handoff is visible on the plan dashboard; explicit CSRF-protected POST and
a matching revision are required. The reviewer must be an active staff member
with both verify_remediationplan and review_recoveryescalation permissions,
distinct from the plan owner and live approver. Acknowledgement is single-use
and records a bounded manual follow-up note only. It is not authorization or
proof of reconciliation, rollback or recovery.

The scheduled workflow worker must be running; failure records are eventually
created on a sweep, not synchronously guaranteed on each transition. Workflow
disablement stops the sweep; live dispatch or recovery feature disablement
alone does not. A single case retains its original failure snapshot rather
than overwriting it as later evidence changes. Reviewers must check current
state out of band. No notifications or case closure workflow in this increment.

Future reversible action support requires an independently validated original
state snapshot, a typed inverse-action catalog, new policy and authorization,
provider-side state fencing, and independent post-rollback verification.
Do not enable live execution until gateway/collector isolation, emergency stop,
reconciliation and deployment checks are independently validated.

Migration 0012 adds the escalation table and dedicated permission.
Tests use mocks and local DB only; no real provider mutation.


## Phase 12.5b — bounded restore and manual compensation

The currently supported external mutations (Docker restart, Jenkins build
retry) cannot be reversed to the prior process/build lifetime. For claimed
restart failures an acknowledged escalation can now receive a single manual
compensation proposal from the plan owner (add_compensationcase permission),
independent verifier approval, operator evidence report and a third independent
verifier review or dispute. Stages expire after one hour, revisions bind the
evidence, and each transition is audited. Approval is review of a proposed
external procedure, not permission to execute it. No automatic compensation,
fence release, incident closure, verified rollback or change to dispatch
outcome is inferred. An expired or disputed case requires out-of-band review.

An actual reversible action is implemented separately for the existing
non-secret SolvAIQ tool_timeout configuration (5–180 seconds). This is not a
Docker/Jenkins rollback. It is opt-in, PostgreSQL-only, for a deployment
explicitly identified as development or staging. Set OPSHUB_CONFIG_ROLLBACK_ENABLED
and OPSHUB_CONFIG_ROLLBACK_ENVIRONMENT only after review; defaults deny.
The setting must already exist in the database. No default/env value,
credential, endpoint, shell command, arbitrary key or auto_remediate can
be restored by this workflow.

The owner needs run_configrollback and mcp.change_systemsetting. An independent
review_configrollback holder approves forward apply and, separately, restore.
The owner performs both writes; a third verify_configrollback holder checks
the restored row. Each grant lasts five minutes; restore must be requested
within 24 hours of apply and verified within 24 hours of restore. An expired
grant requires manual review (no automatic retry). The global stop epoch is
locked before any write stage, including restore; after stop/resume a fresh
restore request may be made from applied state only. Read-only verification
can run while stopped. All state transitions and audits commit atomically.
Other feature flags are not enabled by this workflow.

MCP migration 0003 adds a monotonic row revision incremented by a PostgreSQL
trigger on every update (including existing settings writers). Dashboard
migration 0015 adds the case ledgers. Row ID, value and revision are checked
under a row lock; an ABA change invalidates a case even if the value returns
to the expected value. Compare-and-swap and readback occur in the same
transaction. A newer setting is never overwritten by an old case. Assume
trusted schema/DB administrators; privileged trigger removal, DB restore or
primary-key reuse is outside the guarantees. The readback verifies persisted
configuration, not running worker behavior. No external side effect is made.
UI at /ui/workflow/config-rollback/ and manual compensation on plan detail;
dedicated permissions and CSRF-protected POST are required.

External reversible actions are still unsupported. Add only when an actual
provider supports validated before/after snapshots and atomic conditional
mutation, with independent post-restore verification. Keep external live
execution disabled pending E2E isolation, reconciliation and race tests.
