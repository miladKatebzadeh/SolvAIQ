# Consolidated hardening release gate

Scope: repository-side defense-in-depth and repeatable checks; no production
or real staging operations. Keep all live mutation flags disabled.
Use the existing PR 61 as the single review surface.

| Track | Repository change | Remaining operational evidence |
|---|---|---|
| Gateway/filesystem | private ledger, file identity, unique fences, bounded reads, concurrency cap | dedicated UID/host, ACLs, persistent storage and backup identity |
| Network | optional internal database/broker/cache networks, separate integration and management networks, rendered topology check | firewall egress allowlist, DNS/TLS verification, reverse proxy ACLs, real connection matrix |
| Authentication/secrets | constant-time API key check, opt-in no missing key, Fernet-only new writes, redacted preflight, secure cookies | rotate credentials, separate secret distribution, migrate legacy encrypted settings, trusted HTTPS ingress |
| Database | existing SQL fences, historical migration checks, read-only cross-ledger comparison | least-privilege runtime roles, encrypted backups, migration rehearsal and restore on disposable instance |
| API/limits | per-process gateway cap of four, frame denial in strict mode, existing payload/deadline limits | reverse proxy request/body/time/rate limits across processes and hosts, auth abuse tests |
| Supply chain | read-only CI token, no persisted checkout credentials, manual resolved dependency audit | resolve reported CVEs, lock/hash dependencies and pin reviewed images/actions, audit actual shipped images |
| Chaos/DR | existing fake-provider fault tests, read-only receipt reconciliation tests | kill processes, partition network, restore backups offline, verify real app-level probes and recovery objectives |
| Release | static preflight and this checklist | independent security review and signed operational acceptance |

## Non-executing staging preflight

Use a separate, private runtime env file with OPSHUB_HARDENED_RUNTIME=1,
DJANGO_DEBUG=0, exact DJANGO_ALLOWED_HOSTS, empty or HTTPS-only
CORS_ALLOWED_ORIGINS, distinct generated credentials, PostgreSQL and all
mutation flags off. The new preflight intentionally rejects enabled live,
healing and config restore flags. Existing default local runtime stays
compatible. Strict mode is not a global authentication policy for all views;
route-specific permissions continue to apply. Do not use untrusted forwarded
headers. Configure TLS termination and trusted proxy boundaries separately.

Run python manage.py check_hardening in the intended environment. It checks
configuration, not connectivity. The optional Compose overlay is selected
explicitly with -f compose.yaml -f deployments/celery/compose.hardened.yaml
and requires a modern Compose version supporting !reset. Validate using
config --format json piped to deployments/celery/check_topology.py.
Shared integration networks still permit lateral movement; an external
firewall must constrain destinations. No raw Docker socket mount is allowed.
The overlay is untested on a real host. Keep the gateway off this stack.
Separate web ingress from private stop-state access at the reverse proxy;
enforce per-client request and login rate limits there. Per-process gateway
concurrency does not impose a distributed rate limit.

## Offline reconciliation

Stop admissions and drain or investigate in-flight requests on both sides.
Preserve original ledgers and capture a consistent SQLite backup with SQLite's
backup mechanism (not a raw copy of an active WAL database). From Django,
export claims with python manage.py export_remediation_claims to a protected
0600 file on an authorized host. Transfer only via a private channel. Run
python -m remediation_executor.reconcile --claims /absolute/claims.json
--ledger-snapshot /absolute/ledger.sqlite3 on protected snapshots. Exit 0
means aligned receipts; exit 1 means unresolved or mismatching claims; exit
2 means unusable evidence. No result authorizes retry or verifies recovery.
Do not clear fences, restore old ledgers to resume, or automatically change
statuses. The snapshot tool emits counts, not IDs or credentials.

## Supply-chain review

Run the manual Dependency and runtime inventory workflow. A successful
dependency resolution is not proof of security. The audit checks the resolved
Python dependency set, not containers, operating-system packages or vendored
models; it does not replace immutable builds, SBOM review or a real image scan.
Keep release blocked until findings are reviewed and remediated.

Record actual staging evidence for every remaining item in the table above;
no repository test can certify a host that has not been inspected.
