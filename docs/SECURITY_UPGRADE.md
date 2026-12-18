# Community security upgrade

## Containment and migration

Treat real secrets in Git history, images and caches as compromised.
Restrict access, revoke exposed credentials at the provider, review logs,
invalidate sessions, rebuild clean images and coordinate history cleanup.
File deletion does not revoke credentials. Never paste secrets in tickets.

Stop workers and web access. Take a protected, restorable backup. Before
rotating Django's signing key, use the prior key only offline with a private
Fernet OPSHUB_CREDENTIAL_KEY (retain the existing Fernet key for v2 data).
Run python manage.py migrate_setting_secrets to verify stored credentials
and count older records. Add --apply for atomic conversion. Verify zero
pending. If verification fails or the old key is too short, re-enter newly
rotated provider credentials in a trusted environment before deployment.
Encryption alone cannot remediate compromised upstream credentials.

## Installation

Export settings explicitly. Django no longer loads .env files. Set a new
DJANGO_SECRET_KEY. Debug requires OPSHUB_DEVELOPMENT=1 and is forbidden
in hardened mode. Use HTTPS ingress for session cookies. For Compose copy
deployments/celery/runtime.env.example to .env.runtime with mode 0600.
Use separate random values of at least 32 characters for Django, API and
database passwords. Generate the credential key using Fernet.generate_key().

Inject OPSHUB_DB_ADMIN_PASSWORD separately through the deployment environment,
outside .env.runtime. On existing databases configure OPSHUB_DB_ADMIN_USER
(default opshub) to match the owner, preserve DB_NAME and the volume, and
rotate the owner password in PostgreSQL separately. Changing environment
variables alone does not reset an existing database. Use DB_PASSWORD for
the dedicated opshub_runtime login. Run docker compose --env-file .env.runtime
config --quiet before starting. Never print rendered secrets in CI.

The migration service creates a restricted login once, rejects unmanaged
or elevated roles and checks the password before migrations. Rotate existing
login passwords separately. Use a dedicated cluster with no public schema
CREATE grant or unrelated owner tables. The application role has DML on
owner tables except django_migrations and access to sequences. Keep
independent customers on separate runtimes. Do not delete data on failure.

## Optional first administrator

After configuring the runtime and exporting the database owner password,
run the following from Bash to create the first administrator during startup:

```bash
read -rp "Administrator username: " OPSHUB_BOOTSTRAP_ADMIN_USERNAME
read -rsp "Administrator password (16+ characters): " OPSHUB_BOOTSTRAP_ADMIN_PASSWORD
echo
export OPSHUB_BOOTSTRAP_ADMIN_USERNAME OPSHUB_BOOTSTRAP_ADMIN_PASSWORD
docker compose --env-file .env.runtime up -d --build
unset OPSHUB_BOOTSTRAP_ADMIN_USERNAME OPSHUB_BOOTSTRAP_ADMIN_PASSWORD
```

The `setup-admin` service runs after migration using the restricted
application database role. No bootstrap variables means a successful no-op.
An existing superuser is never reset or replaced; an existing regular user
is never promoted. The password is hashed by Django and is not logged.
Do not put bootstrap credentials in the Dockerfile, build args, repository
or shared runtime env file. Docker administrators can inspect one-shot
container environment values, so after successful startup remove the
completed setup container:

```bash
docker compose --env-file .env.runtime rm -f setup-admin
```

Subsequent normal startups need no bootstrap credentials. Alternatively,
create an administrator interactively with `docker compose --env-file
.env.runtime exec web python manage.py createsuperuser`.

## Compatibility

- DRF APIs including telemetry require X-API-Key matching OPSHUB_API_KEY.
  Health, readiness and the gateway use separate policies.
- Local settings, MCP tools and explicit legacy remediation also require
  X-OpsHub-Admin-Key matching a distinct OPSHUB_ADMIN_KEY. Leave unset to
  disable those privileged APIs. Never embed admin secrets in browser code.
  Use the permission-checked local UI or a trusted server-side client.
  Hosted settings use the existing workspace-bound connector.
- Configure OPSHUB_UI_ALLOWED_ENDPOINTS for both dashboard and API.
  Save approved targets first. Probe JSON accepts only the service name.
  Host overrides and API reindex approval are disabled.
- Hardened Chroma requires OPSHUB_CHROMA_TLS=1. Set OPSHUB_CHROMA_CA for
  a private CA file if needed. OPSHUB_CHROMA_TOKEN requires an exact
  OPSHUB_CHROMA_AUTHORITY host:port and a matching TLS server or proxy.
  Plain HTTP is limited to non-hardened tokenless evaluation.
- DRF throttling is process-local (300/minute per user or peer address).
  Proxy clients may share one budget. Enforce distributed and login limits
  at ingress. Apply egress restrictions, review server ACLs and scan images.
  Test migrations, restore, authorization and vector connectivity on staging.
  Keep live mutation disabled until operational acceptance.
