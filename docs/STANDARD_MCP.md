# Standard MCP integration — 8.4 phase 1

The existing `apps/mcp` package is a legacy tool registry, not an MCP
protocol endpoint. The new independent `opshub_mcp` package uses the official
Python SDK v1 (>=1.30,<2) and local stdio transport. It does not import Django,
Ollama, the legacy executor, or any provider credentials. It does not change
the web, Celery or hosted deployment. No arbitrary code, URL, SQL, command,
tool registration or infrastructure mutation is accepted.

## Set up (local PostgreSQL installation only)

Run existing Django migrations first. Use a separate virtual environment for
the MCP process:

```sh
python -m venv .venv-mcp
source .venv-mcp/bin/activate
python -m pip install -r requirements-mcp.txt
```

As an authorized PostgreSQL administrator create a **new** dedicated login,
without role memberships, table ownership or elevated privileges. In psql:

```sql
CREATE ROLE opshub_mcp_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
\password opshub_mcp_reader
```

Connect to the intended database and apply the narrow column grants:
```sh
psql -d opshub -v ON_ERROR_STOP=1 -f deployments/mcp/grant_reader.sql
```

Adapt the database name; if CONNECT has been restricted, grant it for this
role only. Check inherited/PUBLIC privileges separately; the script grants
only the listed columns but does not revoke unrelated grants. Use a fresh
role, not an existing application account. The example assumes the default
public Django schema. Never expose PostgreSQL to the public internet.

Configure the trusted MCP host to launch the absolute Python path from that
environment, using the repository root as working directory (or set a trusted
PYTHONPATH). Set the following environment values via its private configuration:

```dotenv
OPSHUB_MCP_ENABLED=1
OPSHUB_MCP_INCIDENT_IDS=42,57
OPSHUB_MCP_DB_DSN=host=127.0.0.1 dbname=opshub user=opshub_mcp_reader
```

The IDs are examples; choose the precise incidents the local client may read.
There is no wildcard, automatic expansion or default scope. Supply the reader
password via a protected PostgreSQL password file or a secret-managed DSN.
Use sslmode=verify-full and a trusted CA for remote database connections.
Do not use the legacy application .env or the Django database owner credentials.
The host starts `python -m opshub_mcp` and speaks MCP over stdin/stdout;
stdout is protocol-only, diagnostics go to stderr. Starting it manually
does not display a web page.

## Tools

| Tool | Purpose |
| --- | --- |
| list_incidents | Up to 25 summaries of scoped incident IDs |
| get_incident | Read one scoped summary |
| get_source_freshness | Relevant collection heartbeat timestamps and age |
| get_resource_observation | Latest stored Docker fleet snapshot or Jenkins build summary for the server-bound resource name |

The SDK publishes input schemas and read-only tool annotations. Annotations
are hints, not authorization. Incident IDs are checked against the deployment
scope in the store, query values are parameterized, database projections are
fixed, queries time out, and transactions are read-only. The server rejects
obviously privileged database roles; that is not a substitute for verifying
the actual role grants. Database scope is column-based, not row-level security:
the trusted host/process has access to its reader credentials and can query
the granted columns outside the server. The incident allowlist is an
application boundary, not isolation against a compromised host. Use a separate
database identity and private OS process for each trust boundary; remote
multi-user MCP and hosted workspaces are not supported.

The server never returns raw container logs, console output, incident metadata,
credentials or runbook contents. Resource observations are name-scoped, not
proof of historical event identity or recovery. Prometheus/Alertmanager
incident summaries and source heartbeats are available, but raw metric series
are deliberately not exposed until label-specific binding is implemented.
Treat strings such as incident titles as untrusted, not instructions.

## Tests and next phases

```sh
python -m unittest opshub_mcp.test_server
```

The optional integration suite needs an isolated migrated PostgreSQL test DB
and a dedicated reader role provisioned with the grant script. CI creates both,
tests the actual MCP subprocess with the SDK client, checks discovery and calls,
scope denial, and restricted database grants. The production database and live
infrastructure are not contacted by CI.

Next: scoped Prometheus label identity, read-only live connectors with explicit
egress policy, internal MCP client integration into the diagnostic engine,
and authenticated Streamable HTTP with per-client authorization. Mutating
tools must wait for isolated execution and policy/approval enforcement in 8.3.
No public HTTP endpoint or autonomous remediation is introduced in phase 1.


## Phase 2 — opt-in live infrastructure connectors

The fifth tool, `get_live_observation(incident_id)`, is registered only when
`OPSHUB_MCP_LIVE_ENABLED=1` and valid deployment bindings exist. Existing four
SQL tools remain unchanged. Each incident ID must be in the existing allowlist.
One explicit provider identity is bound per incident. Source/resource are
checked against SQL before and after the call; no model-supplied URL, query,
resource name, HTTP method or credential is accepted.

Example private host environment (replace example IDs, names and identities):
```dotenv
OPSHUB_MCP_ENABLED=1
OPSHUB_MCP_INCIDENT_IDS=42,57,61,70
OPSHUB_MCP_LIVE_ENABLED=1
OPSHUB_MCP_DOCKER_URL=https://docker-reader.example.internal
OPSHUB_MCP_JENKINS_URL=https://jenkins.example.internal
OPSHUB_MCP_PROMETHEUS_URL=https://prometheus.example.internal
OPSHUB_MCP_KUBERNETES_URL=https://kube-api.example.internal
OPSHUB_MCP_LIVE_BINDINGS={"42":{"provider":"docker","source":"docker","resource":"api","identity":{"container_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}},"57":{"provider":"jenkins","source":"jenkins","resource":"team/build","identity":{"build_number":12}},"61":{"provider":"prometheus","source":"prometheus","resource":"HighCPU","identity":{"labels":{"alertname":"HighCPU","alertstate":"firing","instance":"api:9090"}}},"70":{"provider":"kubernetes","source":"docker","resource":"worker","identity":{"namespace":"default","pod":"worker-123","uid":"c0a80101-1234-4abc-8def-123456789abc"}}}
```

Docker uses GET inspect by full immutable container ID and verifies the name
and ID returned. Jenkins uses a fixed job path and exact build number, with
a narrow tree projection. Prometheus queries only the synthetic ALERTS
instant vector with deployment-defined exact label equality matchers and
accepts at most one response series with exactly those labels. Empty results
are absence of a sample, not confirmed recovery. Arbitrary PromQL and
Alertmanager live endpoints are not implemented. Kubernetes GETs one named
Pod and checks namespace/name/UID. This is an explicit administrator association
with an existing incident, not a native Kubernetes incident collector or
automatic dependency discovery. It does not list namespaces/pods.

For each configured provider, set either
`OPSHUB_MCP_<PROVIDER>_USER` and `_PASSWORD` (Basic Auth), or `_TOKEN`
(Bearer) using dedicated read-only credentials, never both.
`_CA_FILE` optionally points to a trusted CA. For Kubernetes use a narrowly
scoped service account/Role with get on pods and resourceNames limited to
the intended Pod; no list/watch, exec, secrets or write verbs. For Jenkins
grant only read access to the intended job. Docker inspect responses contain
sensitive fields internally; use an independently enforced read-only proxy,
never expose the raw Docker daemon or mount its socket. The response
projection never returns environment variables, raw logs, pod specs, arbitrary
labels or credentials. Keep provider-side permissions narrower than host trust.

HTTPS with certificate verification is required. Loopback HTTP is available
only with `OPSHUB_MCP_ALLOW_LOOPBACK_HTTP=1`, and never with connector auth.
The client disables environment proxies and redirects, accepts only GET
and 200 responses, rejects compressed responses, caps raw response bodies at
1 MiB and uses 3-second network timeouts plus an 8-second elapsed streaming
budget. This is not a strict whole-process deadline (DNS and blocking network
operations may take longer); enforce process deadlines/concurrency at the
host. All origins are deployment-owned, not dynamic inputs. Network egress
allowlisting and trusted DNS are mandatory; application URL checks do not
provide complete SSRF or DNS-rebinding protection. Do not share this stdio
process with untrusted users. Provider secrets are independent of Django.

Run unit/loopback tests:
```sh
python -m unittest -v opshub_mcp.test_server opshub_mcp.test_live
```
CI also exercises real MCP stdio discovery, PostgreSQL scope and a loopback
HTTP fixture end-to-end. These tests do not contact real infrastructure or
verify production TLS, network policies or provider RBAC. Internal AI client
integration, remote transport/authentication, durable call audit, live
Alertmanager, native Kubernetes collection and controlled mutations remain
separate phases.


## Phase 3 — internal diagnostic MCP client

Install the optional SDK into the diagnostic worker's existing Python environment
(`python -m pip install -r requirements-mcp.txt`). The web runtime does not need
the SDK if it only queues jobs. For Compose, set OPSHUB_INSTALL_MCP=1 in .env.runtime and rebuild with
`docker compose --env-file .env.runtime up -d --build`. This build argument
installs the optional SDK in the shared image. In a split deployment, inject
MCP credentials into the diagnostic worker only. The existing Compose env_file
is shared by application services, so do not place privileged provider credentials
there if per-process secret isolation is required. The default image behavior
and Jenkins rollout are unchanged.

Configure the independent MCP reader account and explicit incident ID allowlist
from phase 1. In the private diagnostic worker environment set:
```dotenv
OPSHUB_DJANGO_UI_ENABLED=1
OPSHUB_CONTROLLED_WORKFLOW_ENABLED=1
OPSHUB_DIAGNOSTIC_MCP_ENABLED=1
OPSHUB_MCP_ENABLED=1
OPSHUB_MCP_INCIDENT_IDS=42,57
OPSHUB_MCP_DB_DSN=host=127.0.0.1 dbname=opshub user=opshub_mcp_reader
```
Use a dedicated secret-managed DSN or `OPSHUB_MCP_PGPASSFILE` pointing to a
protected PostgreSQL password file. Never use the Django database owner.
Optional live settings are as in phase 2. Only the provider credentials bound
to the selected incident are passed to the child. The SDK inherits its normal
platform-specific safe default environment, not the entire Django environment.
Keep the Python interpreter, repository and deployment configuration trusted.

A new subprocess per incident-linked AI Lab job uses the official SDK to
initialize, discover tools, and call a fixed sequence: get_incident, source
freshness, stored resource observation, optional live observation, then
get_incident again. The child allowlist contains only that incident, which must
already be in the deployment allowlist. Source/resource/status/severity and
occurrence count are compared before and after the calls. This is not an atomic
snapshot across SQL and external providers, and occurrence count is not a
cryptographic event identity. No general chat, REST diagnostic route, hosted
runtime or remediation path is changed.

The client projects returned values into bounded typed fields, discards arbitrary
text and unknown fields, and gives MCP observations separately to the model
after the legacy prompt's compaction. The original context builder, Laya,
RAG and Ollama path remain in place: this is additive evidence integration,
not a replacement of legacy collectors/provider calls. The original report
and independently collected MCP observations are persisted together; the
latter are not model-generated, and remain visible even if Ollama is offline.
No extra inference call is introduced. Tool choices are deterministic,
never LLM-controlled. No write tool is called or advertised to the model.

MCP disabled by default. An out-of-scope incident is marked not_configured;
protocol/config errors are unavailable, individual tool failures may be partial.
A 30-second anyio cancellation budget and ten-second SDK read timeout limit
normal calls; process shutdown can add latency. Legacy analysis proceeds when
MCP is unavailable, with explicit missing evidence status. Do not infer health
or recovery from an absent series, missing evidence or successful tool call.
Local/hosted restrictions and existing controlled-workflow execution gates remain.

CI tests mocked failure/projection/authorization paths and a real SDK stdio
subprocess against disposable PostgreSQL. Real model response quality, live
provider RBAC/network policies, concurrent workload and production timeouts
still require acceptance tests. Remote transport/authentication and durable
per-call audit are later phases.


## Phase 4 — authenticated Streamable HTTP

A separate opt-in entry point, `python -m opshub_mcp.http_server`, serves
the SDK's stateless Streamable HTTP endpoint at /mcp. The stdio server and
internal client are unchanged. This server is an OAuth resource server, not
an authorization server. Use a trusted external issuer that issues RFC 9068
style RS256 JWT access tokens for machine clients. The operator installs the
issuer's RSA public key (at least 2048 bits); no signing key or client secret
belongs on SolvAIQ. It does not fetch arbitrary JWKS or follow token header URLs.

Example deployment environment, in a separate private process:
```dotenv
OPSHUB_MCP_ENABLED=1
OPSHUB_MCP_INCIDENT_IDS=42,57
OPSHUB_MCP_HTTP_ENABLED=1
OPSHUB_MCP_HTTP_ISSUER=https://identity.example.internal/
OPSHUB_MCP_HTTP_RESOURCE=https://mcp.example.internal/mcp
OPSHUB_MCP_HTTP_PUBLIC_KEY=/etc/opshub/issuer-public.pem
OPSHUB_MCP_HTTP_CLIENTS={"client-a":{"incident_ids":[42],"allow_live":false},"client-b":{"incident_ids":[57],"allow_live":true}}
OPSHUB_MCP_HTTP_PORT=8765
```
Retain the separate reader DSN and optional live provider configuration from
earlier phases. Install requirements-mcp.txt. Configure the IdP separately:
token type at+jwt (or application/at+jwt), alg RS256, exact issuer and sole
audience equal to the resource URL, integer iat and exp with at most 900
seconds lifetime, sub equal to registered client_id, and a string scope
containing opshub:read. Live calls require opshub:live in addition to
opshub:read and an explicit allow_live client policy. This is intentionally
machine-to-machine only, not delegated end-user login. Client identifiers
must be registered in deployment policy and incident IDs must be a subset
of the global allowlist. Each tool builds a new narrowed store; the server
never forwards caller tokens to provider APIs. Tool annotations do not grant
access. The SDK handles protected-resource metadata and 401/403 challenges.

Run:
```sh
python -m pip install -r requirements-mcp.txt
python -m opshub_mcp.http_server
```
The process binds ONLY 127.0.0.1. Put a trusted HTTPS reverse proxy on the
same host in front of it, preserve the canonical external Host and
Authorization headers, and expose only /mcp and
/.well-known/oauth-protected-resource/mcp (and any SDK metadata routes
required by the selected protocol). Do not expose the loopback listener
directly, add an HTTP forwarding route, or trust arbitrary forwarded headers.
Terminate TLS at the proxy, restrict network access, cap request headers
and connection rates there, disable credential logging and keep the proxy
timeout consistent with provider and SQL limits. No CORS is enabled; Origin,
when present, must match the canonical HTTPS origin. The SDK additionally
enforces Host/Origin validation. Clients use the issuer's own OAuth flow
and send Authorization: Bearer on every request.

Stateless JSON mode avoids cross-client session affinity and server session
reuse. Request bodies are limited to 64 KiB and five seconds to receive.
There are eight concurrent request slots, a global process-local token bucket
(30 burst, 120/min refill) and per-configured-client tool buckets (10 burst,
30/min refill). Global excess returns HTTP 429; tool excess returns an MCP
tool error. These are bounded single-process safeguards, not distributed
quotas or a denial-of-service guarantee. Use one process, a gateway and
network policy. The synchronous legacy store/connectors can still block an
event loop during provider calls; load testing and worker isolation remain
necessary. No per-call durable audit yet.

Public key rotation and client policy changes require restarting the HTTP
process. Offline JWT validation does not provide immediate IdP revocation;
use short lifetimes and remove a client from policy/restart when necessary.
No token issuance, dynamic registration, automatic JWKS refresh, browser
OAuth UI, refresh token handling, public ingress, TLS configuration of the
actual deployment or multi-tenant hosted support is supplied. HTTP clients
must be compatible with the configured issuer and access-token profile.
The internal AI Lab client continues to use stdio.

CI tests signed tokens, expiration/audience/issuer and client policy checks,
SDK HTTP authentication and metadata, cross-client scope isolation, request
validation and size limits through an ASGI HTTP test client. Real IdP/TLS
integration, proxy configuration, load and production security acceptance
are still required. No production deployment or Django migration is needed.


## Phase 5 — HTTP governance and audit

Opt-in for the authenticated HTTP server; existing phase-4 deployments are
unchanged until enabled. Local stdio and internal diagnostic subprocesses
are not covered. Apply Django migrations before provisioning the writer.
As a database administrator create a fresh unprivileged login
opshub_mcp_audit_writer (no memberships, elevated flags or table ownership),
set its password securely and run deployments/mcp/grant_audit_writer.sql.
Use a distinct reader and writer, pointing at the same migrated database.
The writer has INSERT only on audit_mcpcallevent; do not grant reader or
general application privileges. Review inherited/PUBLIC grants. The
application database owner can still change records; this is not tamper-proof
or a WORM log.

Private HTTP process environment in addition to phase 4:
```dotenv
OPSHUB_MCP_GOVERNANCE_ENABLED=1
OPSHUB_MCP_AUDIT_DSN=host=127.0.0.1 dbname=opshub user=opshub_mcp_audit_writer
OPSHUB_MCP_GOVERNANCE_REDIS_URL=rediss://quota.example.internal:6379/0
OPSHUB_MCP_TOOL_POLICIES={"client-a":{"tools":["get_incident","get_source_freshness"],"per_minute":30},"client-b":{"tools":["get_incident","get_live_observation"],"per_minute":10}}
```
Use protected credentials, verified TLS and a dedicated Redis instance with
noeviction, private network and restricted ACL. Every configured HTTP client
must have a policy (an empty tools list denies every tool). No new tool type
or mutation is permitted. OAuth scopes and incident allowlists still apply.
Tool discovery shows the fixed server catalog, not the client-specific
authorization set. Policies are loaded at startup, not edited by Django.

An atomic Redis Lua counter implements a 60-second first-request-anchored
window per client across processes sharing the issuer/resource namespace and
Redis. 1–120 permitted calls per window, replacing the old local tool bucket
when enabled. The phase-4 global HTTP and concurrency limits remain
process-local; boundary bursts and Redis restart/eviction can reset counters.
Quota errors deny tool admission instead of falling back. Configure a
separate gateway for global abuse prevention.

Each schema-valid call entering the governed handler records a generated
call UUID, request UUID, authenticated client, fixed tool name, authorized
incident ID (or null), phase, bounded reason and elapsed time. It records
started before provider/SQL read, then success/error before returning a
result, or denied when policy/quota rejects the call. Audit failures deny
admission or suppress the result; if a process dies or terminal insert
fails, a started row may lack a terminal row. No tokens, raw arguments,
unapproved incident IDs, provider responses, credentials or exception
details are recorded. X-Request-ID is generated by the server, ignoring
caller-supplied IDs. It correlates the HTTP response with audit events.
Unauthorized HTTP authentication failures, malformed protocol calls,
unknown tools and tool discovery do not enter this audit stream. Use the
gateway's redacted security logs for those. Audit inserts are independent
transactions, not atomic with read-only provider calls.

The Django console /ui/mcp/governance/ is a read-only last-24-hour event
dashboard available only to active staff with audit.view_mcpcallevent.
It shows event-phase counts and paginated details; these are not
Prometheus metrics or distinct-call counts. Audit table is not exposed via
the legacy general audit REST API. Establish operator-managed retention,
backups, storage quotas and alerting before production. CI includes actual
SDK HTTP auth context and audit correlation, real Redis quota and dedicated
PostgreSQL role grants. No live IdP, production Redis/TLS, load test,
central dynamic policy management, stdio audit, external immutable audit
sink or controlled remediation is included.


## Phase 6 — controlled workflow status bridge (read-only)

This increment connects the governed HTTP MCP server to the existing Django
8.3 workflow ledger, including isolated check status and recorded recovery
verification. It deliberately does not add an executor or let a remote MCP
client create, approve, start, cancel, report or verify a plan. All decisions
remain in the Django workflow, under its existing human approval, risk policy,
digest and permission checks. No automated change, command, restart or build
retry is exposed. This is not completion of automatic remediation.

After all Django migrations, run as the trusted PostgreSQL database owner:
```sh
psql -d opshub -v ON_ERROR_STOP=1 -f deployments/mcp/grant_workflow_reader.sql
```
The optional security-barrier view exposes bounded status/timestamp columns
only. It does not expose plan text, evidence, action parameters, identities
of reviewers, policy contents, digests or recovery samples. Do not grant
the MCP reader underlying workflow table access. As with the existing reader,
the application incident allowlist is not database row-level security; the
reader credential itself can read the projection across incidents.

Enable only in the dedicated authenticated HTTP server:
```dotenv
OPSHUB_MCP_GOVERNANCE_ENABLED=1
OPSHUB_MCP_WORKFLOW_ENABLED=1
```
Add get_remediation_status explicitly to the intended client's
OPSHUB_MCP_TOOL_POLICIES and configure the issuer to grant the additional
opshub:workflow scope (in addition to opshub:read). Existing incident scope,
quota and audit rules still apply. Startup checks the projection's existence
and reader grant. No new tool is registered in stdio or the internal AI Lab
client. The optional tool takes only incident_id, returns the latest recorded
plan (or null) and always returns execution_authorized=false. Expired or
scope-invalid proposed/approved plans are labeled accordingly without writing
back. Other recorded states are historical facts; even a stored recovered
status is not a fresh recovery verdict, and a matching scope is not an approval.
The real Django workflow remains authoritative and performs additional
checks (including current policy and permissions).

CI uses the actual SDK HTTP handler, scoped JWTs, real PostgreSQL projection,
Redis quota and insert-only audit role. It also runs the Celery broker smoke
test against PostgreSQL rather than SQLite shared-memory tables to avoid the
observed concurrent read/write lock failure. Production provider/IdP testing,
a dedicated mutation executor with enforced approval and recovery gates,
and public deployment remain out of scope.
