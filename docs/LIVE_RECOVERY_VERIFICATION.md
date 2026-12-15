# Phase 12.4 — automatic recovery observation after live restart

An acknowledged live dispatch enrolls the existing RecoveryCheck in the same
transaction as the receipt, moves MANUAL to VERIFY with a system PlanEvent,
and leaves the incident unchanged. Cancellation during dispatch is respected.
Unknown or crash-left claims remain fenced and are not enrolled. Legacy
acknowledged manual reports use the same stronger verification; a live claim
without a check cannot pass final review.

The collector stores a minimal versioned projection of successful Docker
inspect, including full identity, deployment label, lifetime, request-start
timestamp, explicit health, restart count and state flags. No raw inspect
payload, secrets, or additional provider calls are stored or added. Name-only
metrics and failed inspect cannot stand in for this evidence.

The existing periodic verification worker checks the exact persisted target,
preflight lifetime and incident scope. It requires a new StartedAt after
claim, a nondecreasing restart count (manual Docker restart need not increase
it), explicit healthy status, running state, no OOM/paused/restarting flags,
post-report fresh observations, and resolved incident status. Three distinct
observations over at least two minutes with no gap over 90 seconds and the
same lifetime/count are required, within the existing 30-minute window.
Missing, stale, future, changed or unhealthy evidence blocks verification.
The independent reviewer must still record PASS, which rechecks evidence
under the existing workflow locks. No automatic incident closure, rollback,
execution retry or fence release.

## Activation blockers

This is observed health, not causal proof of which actor restarted a
container, application-level end-to-end availability, or uninterrupted
health between samples. The existing collector must be trusted, isolated
and pointed at the same non-production Docker host as the gateway, with
read-only ACLs, synchronized clocks, bounded collection latency and no
cached or fabricated inspect responses. Existing stored metrics without the
new projection cannot verify live recovery. Collector cycles slower than the
freshness budget, or targets without Docker health checks, will not pass.
The separate gateway's deployment, proxy, reconciliation and emergency-stop
blockers remain; live execution must stay disabled pending validation.

CI uses mocked transport and database fixtures. No real Docker restart,
deployment or credential changes. Run:
`python manage.py test apps.dashboard.test_live_recovery apps.dashboard.test_recovery apps.dashboard.test_remediation_dispatch --noinput`.
