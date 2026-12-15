# Phase 12.5a — controlled failure handoff for restart

Restart is not reversible: OpsHub cannot restore process memory, connections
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
