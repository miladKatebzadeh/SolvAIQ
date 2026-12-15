# Phase 12.3b — standalone restricted execution gateway

This is an implementation for review, not a deployed service. Do not turn on
Django live dispatch. No Compose wiring, Docker credentials, public listener,
automatic retry, recovery success claim or rollback is introduced.

## Contract

The separate WSGI factory is `remediation_executor.wsgi:create_app()`.
It accepts only POST /v1/restart, the exact version-1 dispatch envelope, a
dedicated bearer credential and matching UUIDv4 Idempotency-Key. It rejects
production, arbitrary actions, extra fields, stale grants (max 30 seconds),
unknown targets, changed full IDs, names, labels, state, health, restart counts
or lifetime markers. The allowlist is independently deployment-owned.
A successful 202 matches the existing Django client contract. It means the
gateway recorded a provider acknowledgement, not that the service recovered.

## Configuration and isolation (not enabled by this change)

Use one isolated non-production host, one gateway deployment and one durable
local SQLite file on a protected persistent filesystem (no NFS, replication,
clones or multiple independent ledgers). The runtime user must not control the
allowlist or enable file. Provision a dedicated high-entropy token via secrets
management; do not share with the read-only or legacy executor. Environment
variable names (no values shipped):

- OPSHUB_GATEWAY_SERVER_TOKEN
- OPSHUB_GATEWAY_TARGETS_FILE: absolute protected JSON file containing an array
  of exact source, kind, resource, environment and 64-character container_id
  objects matching the Django static inventory.
- OPSHUB_GATEWAY_LEDGER: absolute path; initialize once explicitly using
  Ledger.initialize(path), with a restrictive umask and protected directory.
  Do not recreate after loss or restore a stale backup.
- OPSHUB_GATEWAY_PROXY_SOCKET: absolute path to a dedicated, ACL-enforced local
  proxy, not the unrestricted Docker socket. The proxy must independently
  permit only GET /containers/{allowlisted full ID}/json and POST
  /containers/{allowlisted full ID}/restart; deny all other methods and paths.
- OPSHUB_GATEWAY_ENABLE_FILE: protected absolute file; only exact content
  enabled followed by a newline permits a call. Missing/unreadable means stop.

The WSGI factory must be hosted behind a private HTTPS listener with verified
TLS, authentication-header integrity, bounded request size and timeouts,
no automatic retries, network ACLs and dedicated runtime credentials.
No direct exposure or development server in production. The proxy and TLS
deployment are external dependencies and have not been provisioned or tested.

## Failure semantics

Durable SQLite claim precedes provider I/O. Unique request ID, resource and
full container ID fences persist across restarts and concurrent workers.
Records contain an envelope digest, timestamps and status only. Rejected,
unknown and crash-left claimed rows remain fenced. Only out-of-band incident
reconciliation may determine the actual state; there is no reset endpoint.
No automatic rollback or second submission. Protect and export ledger records
for audit; no automatic central audit export is provided here.

The enable file is checked before claim and immediately before dispatch. It
cannot cancel a call already in progress. The separate inspect and restart
calls are not atomic; Docker offers no compare-and-restart operation here.
External actors can change state between calls. Socket timeouts are not hard
end-to-end deadlines and a timed-out restart may still run. Before activation,
validate trusted proxy isolation, sole-writer controls, clock synchronization,
durability/crash recovery, emergency-stop semantics, independent recovery
verification and reconciliation, including legacy executor credential isolation.
Bearer authentication does not independently verify the Django human approval;
the trusted dispatch service remains responsible for it.

## Tests

CI runs the standalone unittest suite with a fake provider and a temporary
ledger. No Docker socket or real restart is used. Run:
`python -m unittest discover -s remediation_executor -t . -v`.
