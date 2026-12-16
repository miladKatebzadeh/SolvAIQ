# Consolidated hardening release gate

Scope: repository-side defense-in-depth and repeatable checks; no production
or real staging operations. Keep all live mutation flags disabled.
Phase 12.8b was reviewed in PR 61. Follow-up release verification does not authorize deployment.

| Track | Repository change | Remaining operational evidence |
|---|---|---|
| Gateway/filesystem | private ledger, file identity, unique fences, bounded reads, concurrency cap | dedicated UID/host, ACLs, persistent storage and backup identity |
| Network | optional internal database/broker/cache networks, separate integration and management networks, rendered topology check | firewall egress allowlist, DNS/TLS verification, reverse proxy ACLs, real connection matrix |
| Authentication/secrets | constant-time API key check, opt-in no missing key, Fernet-only new writes, redacted preflight, secure cookies | rotate credentials, separate secret distribution, migrate legacy encrypted settings, trusted HTTPS ingress |
| Database | existing SQL fences, historical migration checks, read-only cross-ledger comparison | least-privilege runtime roles, encrypted backups, migration rehearsal and restore on disposable instance |
| API/limits | per-process gateway cap of four, frame denial in strict mode, existing payload/deadline limits | reverse proxy request/body/time/rate limits across processes and hosts, auth abuse tests |
| Supply chain | read-only CI token, no persisted checkout credentials, pinned CI actions, automatic and manual resolved dependency audits | resolve reported CVEs, lock/hash dependencies and pin reviewed images, audit actual shipped images |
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

Run the Dependency and runtime inventory workflow manually for a release
candidate. It also runs on dependency, Dockerfile and audit-workflow changes
in pull requests and on master. It resolves four separate clean Python 3.12
profiles: web, Celery/Flower, Celery/Flower plus MCP, and standalone MCP.
Versions and audit results appear in the individual job logs. Each profile
must resolve, pass pip check, and complete a strict installed-package audit;
no ignored advisories or continue-on-error. Audit tooling uses a separate
virtual environment. Both image Dockerfiles and CI use the same reviewed
pip pin in requirements-build.txt; use it when provisioning a standalone
MCP environment as well. The initial audit detected advisories in the
runner's seed pip 25.0.1, so the pin is installed before resolving runtime
dependencies and is itself included in the audit. No vulnerability is
ignored. Checkout and setup-python actions are pinned to the
commit behind their existing major tags at review time; review updates
before changing the pins.

A successful dependency resolution is not proof of security. The audit does
not inspect optional Drain3/reranker environments, OS packages, containers,
vendored models or the exact packages shipped by an independently built image.
It does not replace immutable builds, SBOM review or a real image scan. Keep
release blocked until findings are reviewed and remediated.

Record actual staging evidence for every remaining item in the table above;
no repository test can certify a host that has not been inspected.

The hardened topology validator now requires the exact known service/network
memberships, loopback-only web/Flower target ports, expected named volumes,
and application capability/privilege protections. It rejects unexpected
service modes, host/bind mounts and external network/volume backends. It is
a static contract: new services or planned topology changes must update the
policy and tests explicitly. It cannot prove live egress or host isolation.

## Initial inventory findings (2026-12-16)

The initial web/Celery scans reported advisories for the resolved
cryptography 49.0.0, chromadb 1.5.9, orjson 3.13.0, and pip 25.0.1.
The stricter cryptography minimum is 50.0.2 (within the patched 50.x major);
pip is pinned to 26.3.1. Re-run all profiles and functional tests to verify.
The audit listed no fix versions for chromadb (PYSEC-2026-311,
PYSEC-2026-3813/3814/3815) or orjson (PYSEC-2026-4403/4404/4405/4406).
The local runtime now uses the Chroma v2 HTTP API with standard-library
JSON and local embeddings. Rebuild from a clean environment to remove the old
SDK and its orjson dependency. Keep strict inventory checks on every profile.
The hosted environment remains outside this local inventory.

## Vector compatibility

The service must expose Chroma v2 on the configured private host and port,
with default_tenant/default_database. The old v1 heartbeat fallback was
removed. Validate against a disposable collection before rollout. Verify
counts, filtered queries, indexing and revision pruning. Keep existing
collection names and model settings. No reindex or data deletion on upgrade.
The default MiniLM encoder reuses the trusted local Chroma ONNX cache or
downloads the checksum-verified archive on first use. Pre-provision that
cache for offline workers. Custom model names require sentence-transformers
in the deployment. The CI encoder smoke test uses synthetic input.
SQL retrieval is still available on vector failures. Inspect index failures
separately. The external Chroma server requires independent version and
access review before deployment. Removing the Python SDK does not patch it.
