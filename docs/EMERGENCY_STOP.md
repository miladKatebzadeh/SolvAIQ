# Phase 12.6a — secure remediation emergency interlock

Migration 0013 initializes a singleton database interlock STOPPED and revokes
previous unused live grants. Missing control row blocks live grants/claims.
This is scoped to the secure restart path, not an isolation guarantee for the
legacy executor or external Docker actors.

Authorized staff can stop from /workflow/stop/ (explicit POST, CSRF, reason).
The stop operation takes a global row lock before revoking unused ready
dispatches. Live grant and claim take that same row lock before incident,
plan and dispatch locks, giving a consistent ordering on PostgreSQL.
A stop rotates the UUID epoch, cancels pending resume and revokes unused
grants. Consumed claims and permanent target fences are retained. After claim,
the client checks the current epoch again before submitting. A lost response
or suppressed submission remains unknown, not safe to retry.

Resume requires a request by a staff user with dashboard.stop_remediation and
approval by a distinct staff user with dashboard.resume_remediation. The
requester is revalidated, the epoch rotates at both steps, and old grants
cannot be restored. A revoked per-plan grant requires a new eligible plan;
no clearing of permanent target fences is introduced. Audit events record
each operation and reason; do not include secrets in reasons.

## Gateway interlock (coordinated deployment required)

Protocol v2 binds a UUIDv4 epoch to each live request. The standalone Gateway
rejects v1 and requires the epoch to match its independently protected local
enable file before claiming and immediately before attempting provider
mutation. The file format changes to exactly `enabled:<uuid>\n` (newline,
lowercase canonical UUIDv4). Missing, malformed, old-format, or mismatching
file means disabled. Django cannot write the file and its UI does not claim
Gateway confirmation.

Emergency procedure: remove/disable the Gateway file and stop Django dispatch
as independent controls. Reconcile all in-flight/unknown requests out of band.
Resume the Django gate with independent approval; only a separate authorized
deployment operator may atomically provision the new matching epoch file
after isolation, reconciliation and policy checks. Do not automate this
coordination or treat the database UI as a remote kill command. Upgrade
both ends together with live execution disabled.

A DB stop is serialized against new grant/claim transactions, not an already
released network submission. Gateway file checks have a residual check-to-call
race and cannot cancel a provider mutation in flight. A distributed atomic
stop, centrally confirmed Gateway state, cancellation and legacy isolation
are not delivered here. Keep live execution disabled pending those deployment
and end-to-end checks.

Read-only recovery and audit remain available while dispatch is stopped.
All tests use mocks/temporary files and databases; no real provider changes.


## Phase 12.6b — online stop-state interlock

Migration 0013 and its original model and revocation behavior are preserved.
Migration 0014 adds a five-minute resume-request expiry. Pending requests
without a timestamp (from the earlier version) cannot be approved; submit a
fresh request. Stop and the independent local epoch file remain mandatory.

The WSGI gateway additionally checks the Django epoch over private HTTPS at
both existing gateway checks; the protected local file is re-read after the
network request. Missing credentials/configuration, stale/mismatching epochs,
disabled features, invalid responses and connection failure deny execution.
The envelope remains the existing v2 with field epoch. No protocol rename.

Configure OPSHUB_REMEDIATION_STOP_READ_TOKEN on Django and
OPSHUB_GATEWAY_STOP_READ_TOKEN, OPSHUB_GATEWAY_STOP_ORIGIN and optionally
OPSHUB_GATEWAY_STOP_CA_FILE on the gateway. The credential must be separate
from the preflight and mutation credentials. Route GET
/api/remediation/stop-state/ privately to the primary database with no caching
or retries. Keep the existing local enabled:<uuid> file format and deployment
procedure. No central confirmation of gateway state or cancellation of an
in-flight request is implied. Keep live execution disabled until deployment,
isolation and race/partition checks are verified.
