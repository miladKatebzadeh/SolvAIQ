# Controlled agentic workflow — phase 1

This local Django feature implements a deterministic, durable state machine
around the existing read-only diagnostic pipeline. PostgreSQL is authoritative.
It intentionally does **not** install LangGraph or introduce an execution
adapter. No approval or UI transition executes code or infrastructure actions.

## Enable
Stop all application processes and old workers before changing the flag. First
disable any stored automatic remediation setting. Install the release, migrate
and configure every web/worker/collector process with:

```dotenv
OPSHUB_DJANGO_UI_ENABLED=1
OPSHUB_CONTROLLED_WORKFLOW_ENABLED=1
```

In Compose place the flag in the private runtime env file and rebuild/recreate
all application containers. Do not expose the legacy API publicly. The flag
blocks the legacy MCP run endpoint, legacy executor, automatic diagnosis
execution and attempts to enable auto_remediate via the settings service.
It does not retrofit all legacy API authentication, egress or sandbox flaws.
Turning off the flag restores legacy behavior, so do not treat rollback as a
security measure. Hosted/workspace runtimes are intentionally unsupported.

## Roles
Create at least two distinct active staff users; do not share superuser
credentials. Assign permissions through Django groups:
- Operator: dashboard.add_diagnosticjob, dashboard.add_remediationplan,
  incidents.change_incident.
- Reviewer: dashboard.review_remediationplan.
- Verifier: dashboard.verify_remediationplan. May be the reviewer, but never the
  plan owner. Reviewer/verifier permissions grant read access to all plan
  snapshots in the local installation; assign only to trusted staff.

A superuser still cannot approve or verify their own plan. No API endpoint
exposes arbitrary transitions. All UI decisions are CSRF-protected POSTs.

## Lifecycle
1. Run a fresh incident-linked AI Lab analysis. The worker records the
   server-derived incident identity, occurrence key/count, source, resource
   and severity before diagnosis. The report must be complete, at most one
   hour old, engine_status=ok, with nonempty evidence and a matching live
   unresolved incident. Older reports lacking scope require reanalysis.
2. From the report, propose a human-authored bounded plan, including rollback
   and stop conditions and verification criteria. AI steps are advisory.
   The snapshot and SHA-256 digest are stored. One plan per diagnostic job,
   at most one active plan per incident. No in-place plan editing.
3. A different reviewer approves or rejects with a required note. Review
   expires after one hour; approved plan can be started for 30 minutes.
   Scope changes or resolution before starting invalidate the plan.
4. The owner records start of manual work. Current permissions and approval
   validity are checked again. Any actual action is performed outside OpsHub
   through authorized organizational change procedures.
5. The owner records the manual outcome. An independent verifier records
   pass/fail with evidence. Verification is a human attestation, not automatic
   proof of recovery. Monitoring alone controls Incident resolution.
6. Owner or reviewer can cancel/abandon active plans; cancellation does not undo
   external work. To revise a terminal plan, use a fresh analysis and proposal.

Transitions lock the incident and plan in a transaction, compare the submitted
state/digest, revalidate scope and roles, and atomically append PlanEvent and a
minimal AuditEvent. The digest detects accidental snapshot changes; this is
not a tamper-proof external audit log or cryptographic authorization token.
Manual notes and reports are not sent to the broker. Only bounded state
maintenance is scheduled by Celery, on the existing maintenance queue every
60 seconds when diagnostic Celery mode is enabled. Expired windows fail closed
even before sweeping. For local worker mode an administrator can run:

```sh
python manage.py expire_workflow_plans
```

Changed scopes are evaluated on display and persisted on attempted transition
or a later proposal. Manual work/verification has no automatic expiry because
abandoning recorded work silently would be unsafe; supervisors should close
abandoned plans explicitly. No automatic remediation, execution token, or
infrastructure credentials are issued.

## Validation and next gate
CI tests role separation, stale reports, incident changes, approval expiry,
duplicate plan/replayed action rejection, manual outcomes, CSRF, legacy
execution denial, and concurrent approval on PostgreSQL. Browser acceptance,
production authorization/security review and independent evidence-based
verification still remain. Later phases should introduce typed policy-checked
action schemas, a dedicated isolated executor, durable per-step checkpoints,
and independent telemetry verification; never execute arbitrary generated code.
