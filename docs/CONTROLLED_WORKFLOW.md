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
   validity are checked again. Any actual action is performed outside SolvAIQ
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


## Phase 2 — structured action planning

New plans use schema version 2 and require one to three typed actions from a
server-owned versioned catalog. The existing diagnostic LLM may return optional
`action_candidates` alongside its normal report; malformed, unknown, duplicate
or cross-source candidates are discarded as a group, without failing diagnosis.
No additional inference call is required. Candidates contain a type, strict
parameters and rationale only; they are not approvals or runnable tool calls.

The operator explicitly chooses each action, selects a report evidence item,
and enters rationale. The target (incident ID, source, resource) is bound by
the server. Only `observe_metrics` accepts a parameter (integer 5–60 minutes);
other actions accept an empty object. The catalog includes evidence review,
container inspection, build review, metric observation, alert review, manual
container restart, manual build retry and escalation, filtered by incident source.
Change-type entries are inert descriptions; no adapter is registered. Free-text
manual steps, rollback and verification remain required. Evidence references bind
to the report snapshot, not independently verified observations.

Canonical action snapshots (including catalog version, target, effect, evidence
text/index and parameters) are part of the plan digest. Approval/start revalidate
the snapshot against the catalog. Legacy schema-1 manual plans retain their
original digest and review history; new plans cannot omit structured actions.
No arbitrary command, URL, credential, tool ID or executable code field is
accepted in action parameters. Rationale and manual notes are displayed as
untrusted text and are never interpreted as commands. The catalog's effect is
descriptive, not a risk score or a policy decision. Future changes to catalog
semantics require a new version or explicit invalidation/replanning.

Enable as in phase 1, migrate again and restart the same web/worker processes.
Existing legacy reports may lack model candidates; operators can still select
catalog actions if the report satisfies phase-1 eligibility. A real Ollama
response quality benchmark, automated executor and independent
telemetry verification are separate gates.

## 8.3.3 — Policy and risk for manual work

Apply dashboard migration 0005 before restarting all processes with the same
configuration. The default is an empty inventory. Read-only actions are low
risk and escalation is medium. Both retain staff permissions and independent
review. Changes are high risk. Any failed rule blocks the entire submission,
approval or manual start. No execution capability is added.

Set OPSHUB_WORKFLOW_POLICY to a JSON string keyed by exact incident source
and exact resource identifier. For example, for one staging container only:

```json
{"docker":{"api":{"environment":"staging","blast_radius":1,"allow":["restart_container"],"rollback_verified":["restart_container"]}}}
```

Only register unambiguous targets. If multiple environments share an identifier,
leave it unconfigured. Operators must confirm the number of resources potentially
affected, including downstream dependencies, and independently test rollback
before listing a kind in rollback_verified. This is a deployment attestation,
not live dependency discovery or a rollback test. Review the actual rollback
procedure, stop conditions and any free text against the selected actions.
Never treat approval as permission for unlisted work.

Changes require development or staging, integer blast_radius of exactly one,
and the kind in both lists. Production, unknown targets and malformed rules
cannot authorize changes. In addition to phase 1 permissions, assign the
owner to **OpsHub Change Operators** and the independent reviewer to
**OpsHub Change Reviewers** through Django groups. Even superusers need
explicit membership. The LLM, report metadata and browser supply no policy facts.

The submitted risk snapshot is bound to the plan digest. Current rules and
memberships are checked again under the workflow locks at approval and start.
Increment VERSION when changing rule semantics. If the assessment changes,
cancel and submit a fresh plan. Rejection, cancellation, outcome reporting and
verification retain their existing role and state checks. Old structured
read-only plans keep their digest. Replan old changes and text-only plans
before starting work. Historical text-only approval is review only.

## 8.3.4 — Optional isolated read-only checks

Apply dashboard migration 0006. Keep the controlled workflow flags on.
The additional OPSHUB_ISOLATED_CHECKS_ENABLED flag defaults to 0. Set it
to 1 only on a Linux runtime with libseccomp.so.2 available, PostgreSQL row
locks and a trusted, read-only application installation. Restart all processes.
Use a non-root service account. No Docker socket or worker credentials are needed.

For a supported structured plan, an independent reviewer can explicitly
approve one isolated run in addition to manual review. Ordinary approval
never grants execution. The owner must separately select Run approved isolated
checks once while approval is current. Neither step happens automatically.
The existing CSRF-protected decision form binds both to the state and digest.
Starting manual work first closes this option. Manual reporting and independent
verification are still required. Completion describes computation only.

Supported plans contain exclusively the following actions:

* review_evidence counts characters, lines and literal occurrences of error,
  failed, exited and timeout in the selected evidence.
* inspect_container summarizes the latest stored exact-name Docker observation.
* observe_metrics summarizes peak CPU and memory over up to 200 most recent
  Docker samples in the selected window.
* review_build summarizes the latest updated exact-name Jenkins record.

Latest records may be stale. No live infrastructure access, alert processing,
escalation, restart or build retry is provided. Unsupported or mixed plans
retain manual review only. No recovery verdict is inferred.

The web process reads scoped collector fields and sends a bounded JSON
projection to a fixed Python subprocess with isolated imports, empty environment
and closed extra descriptors. The child installs a default-kill syscall filter
before reading input. It has no file-open, socket or process creation calls.
The limits per worker are 128 MiB address space, one CPU second and three
seconds elapsed. Setup failure, invalid output, missing observations or timeout
stop subsequent steps. There is no fallback to legacy tools or model code.
This isolates fixed computations and does not sandbox arbitrary programs.

Each request commits a one-use claim before processing. Each step locks the
incident, plan and attempt, rechecks policy, identities, approval, expiry and
digest, then commits its numeric/boolean results before continuing. A cancellation
can take effect between steps. A crash cannot replay the attempt. The existing
expiry sweep closes interrupted runs after 30 seconds. Review partial results
and submit a fresh plan for another attempt. Disable the extra flag to stop
new checks without disabling the controlled workflow.

## 8.3.5 — Automatic recovery verification

Apply dashboard migration 0007. Set OPSHUB_RECOVERY_VERIFICATION_ENABLED=1
alongside the controlled workflow flags and restart all services to enroll
new outcome reports. The default is off. Existing manual reports retain their
original workflow. Turning enrollment off does not remove a recorded gate.
This feature reads collector data independently of the isolated checks flag.
No model output, manual note or isolated process exit code proves recovery.

Celery diagnostic mode schedules opshub.workflow.verify once a minute on
opshub.maintenance. Otherwise run the following command every minute:

```sh
python manage.py verify_workflow_recovery
```

The sweep checks up to 100 due plans, oldest assessment first. Monitor
throughput and collector cadence. Use a collection interval well below 60
seconds. A check requires a resolved incident with unchanged occurrence and
scope plus three distinct healthy source timestamps after the report spanning
at least two minutes. The latest sample must be at most 90 seconds old and
successive samples at most 90 seconds apart. Missing, future, stale or
unhealthy data resets the streak. The panel retains the first and last two
timestamps. These are sampled observations. Short failures can be missed
when collectors overwrite rows between checks.

* Docker requires running, no OOM and a stable restart count. Healthcheck
  incidents additionally require explicit healthy status.
* Jenkins requires a successful build newer than the failed number, observed
  after reporting and covered by a successful Jenkins collection. Heartbeats
  alone cannot advance the streak. Changing build number restarts the window.
* Prometheus and Alertmanager require an explicit NORMAL row matching the
  incident fingerprint, including the provider and applicable label set.
  At most 200 recent same-name candidates are searched. Absence is unknown.

A changed scope or occurrence, invalid report binding or 30-minute deadline
ends eligibility. Record failure or cancel and replan. Reviewers can still
record failure without healthy telemetry. The last assessment remains visible
with its timestamp. A pass rechecks telemetry under the incident and plan
locks. Status changes appear in the workflow history. Only an independent
human verifier can pass the plan after reviewing its specific criteria.
The assessment never resolves incidents, runs changes or initiates retries.

## 8.3.6 — Outcome feedback for human planning

Migrate through dashboard 0008. Set OPSHUB_AGENTIC_FEEDBACK_ENABLED=1
with the controlled workflow flags and restart the web processes to opt in.
The default is off. Disabling the flag stops new snapshots, ratings and ranking.
Existing plan history remains visible to authorized readers.

At proposal time, validated original model candidates are frozen in the
digest-bound report, including an empty list when none are valid. Inspect
the original suggestions on the review page. During pass or fail only, the
independent verifier can rate the set as helpful or unhelpful, or abstain.
The rating is recorded on the same event as the decision. A failed plan may
still have useful suggestions. A pass may reflect a different human choice.

AI Lab and the proposal form compute guidance locally from up to 50 recent
verification events in 90 days for the same owner and incident, across
occurrences. Scope identity, current policy assessment, catalog validation,
plan digest, terminal event and verifier identity must match. Rejected,
cancelled, unverified and pre-enrollment plans do not contribute. The five
latest matching plans are linked. Counts compare suggested and selected
kinds with exact parameters, regardless of rationale. A match does not
prove that the suggestion caused the selection or that the action ran.

Only single-action outcomes rank matching structured candidates. The score
is (passes + 1) / (passes + failures + 2). Ties preserve model order.
Two or more failures without a pass move the candidate into a caution list.
The full permitted catalog remains available for human planning. Multi-action
plans contribute only to history and selection and rating totals. Recovery
evidence is indicated separately from manual verification. Ratings do not
change the outcome score.

This is advisory presentation. It never sends prior notes or telemetry to a
model, trains model weights, changes the model's original answer, authorizes
actions, or relaxes approval and recovery gates. Free-text recommendations
are outside the structured ranking. No historical data backfill is required.
