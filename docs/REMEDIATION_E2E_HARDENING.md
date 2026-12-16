# Phase 12.8a — cross-boundary remediation tests and hardening

The integration suite exercises the Django workflow, PostgreSQL availability
gate, read-only preflight, policy-bound independent grant, real HTTP request
serialization/response validation, WSGI gateway, temporary SQLite gateway
ledger, online stop-state endpoint and client, recovery projection and
independent final review. Network transport is replaced in-process and Docker
is a fake provider. No live network or infrastructure mutation is authorized.

## Tested scenarios

- One acknowledged request crosses both ledgers, cannot be replayed, and enters
  recovery observation. Three stable samples and a different human verifier
  are still required.
- Lost gateway acknowledgement leaves a durable unknown Django outcome and
  submitted gateway claim; replay is denied, escalation persists and the
  policy breaker opens.
- Emergency stop after gateway inspect but before the final epoch check denies
  mutation. A control-plane partition before gateway claim also denies it.
- Reject missing, non-boolean or true OOMKilled state at preflight and gateway
  independent inspect; the envelope is unchanged.
- Recheck deadline after initial remote stop lookup, before gateway ledger
  claim. Stop lookup requires no-store, rejects nonzero Age, malformed,
  oversized or redirected responses, and denies a completed lookup taking
  longer than four seconds. Socket timeouts are not a hard total deadline.
- Existing suites cover local configuration restore, permissions, state
  drift, ABA writes, concurrency, cancellation and emergency resume.

## Release gate (not exercised by CI)

Keep live execution and self-healing flags disabled on real deployments.
Before any separate authorized staging trial, validate PostgreSQL migrations
and backup recovery; isolated gateway host and persistent ledger; private TLS
and distinct credentials; uncached primary DB stop reads; independent local
epoch file; restricted Docker proxy ACLs; collector identity, clocks, and
application-level recovery probes. Reconcile all outstanding/unknown claims
without clearing fences. Exercise network partitions, process/host failure,
concurrent external changes and stop/resume using disposable non-production
targets with explicit operator authorization. Test rollback only for genuinely
reversible state changes.

Do not treat CI as proof of live TLS/ACL isolation, atomic inspect-and-restart,
instant distributed cancellation, causal recovery, or production readiness.
No automatic plan creation, approval, restart, retry or fence release. An
in-flight mutation cannot be cancelled and a final-check-to-provider race
remains. External rollback adapters are not delivered. No real staging or
production test is performed by this pull request.


## Phase 12.8b — local gateway filesystem and durable fence hardening

The gateway now rejects symlink and hardlinked ledger files, requires a
regular file owned by its effective UID with mode 0600, and checks the
immediate parent directory owner and write permissions. Initialization
uses exclusive creation at mode 0600. Existing ledgers are never reset.
Before upgrade, while stopped, an authorized operator must verify the
existing ledger's identity, ownership, and contents, then correct its mode
if necessary; do not initialize a replacement. No automatic chmod/chown,
deletion, or migration of ledger files occurs.

The running gateway pins device/inode identity and checks it at connection,
transaction boundaries and immediately before provider mutation. It also
checks the expected columns and single-column unique constraints for the
request, resource and container before accepting claims. SQLite connections
are explicitly closed after each transaction. Missing or replaced storage,
unsafe permissions or missing fences block new mutation. If the ledger
changes during inspection, the original claim remains unreconciled.

The allowlist and local enable flag must be regular, single-link files
owned by root or the service UID, not group/world writable, in protected
directories. Reads are bounded (64 KiB allowlist, 45-byte enable file),
reject leaf symlinks and do not block opening FIFOs. Invalid JSON constants
are rejected. Keep configuration/enable files independently controlled by
the deployment operator (prefer root-owned read-only files). The code checks
the immediate parent, not every ancestor, mount or ACL. Protect all
ancestors, SQLite journal files and the service identity at deployment;
use a dedicated local filesystem and a single gateway host.

These are defense-in-depth checks under a trusted host/filesystem assumption,
not a guarantee against a privileged host attacker, same-inode modification,
storage rollback, or path replacement in a residual check-to-use window.
A restarted process cannot identify an older valid database by inode alone.
Do not replace or restore a ledger to resume execution. Stop and reconcile
both ledgers and provider evidence before any separately authorized trial.
No fence release or automated repair is introduced.

New tests exercise file replacement before and during inspect, missing
uniqueness, unsafe permissions, symlinks, hardlinks, FIFOs, size limits
and invalid JSON. Live deployment and host permission checks remain separate.
