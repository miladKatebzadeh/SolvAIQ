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
