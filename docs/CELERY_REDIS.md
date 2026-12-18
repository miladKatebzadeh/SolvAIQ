# Durable diagnostic processing with Celery and Redis

## CPU image

The default build uses ONNX Runtime for MiniLM and keyword routing in place of
Laya. Ollama stays external. Custom SentenceTransformer embeddings and the
optional reranker still require a separate image with their dependencies.
Keep the Compose project name and existing database credentials unchanged.

To build and inspect the shared image without starting services, export the
existing database owner password as described in [the installation guide](SECURITY_UPGRADE.md#installation), then run:

```bash
docker compose --env-file .env.runtime build web
docker image inspect opshub-local:celery --format '{{.Size}}'
docker run --rm opshub-local:celery python deployments/celery/check_image.py 0
```

For the optional Laya router, set `OPSHUB_INSTALL_LAYA=1` in the shell before
building (or pass `--build-arg OPSHUB_INSTALL_LAYA=1` with docker build).
This downloads CPU PyTorch and adds substantial size. Use check_image.py 1
for this variant. Disabling Laya at runtime alone cannot remove installed
packages. The runtime Python environment lives in /opt/venv. In a derived
image use `/usr/local/bin/python -m pip --python /opt/venv install` to extend it.

## Scope and design
This is the first production-oriented migration of the local Django AI Lab queue.
The existing REST diagnostic route, standalone collector, and synchronous knowledge
ingestion/indexing are unchanged. Do not use this worker to execute remediation.
PostgreSQL remains authoritative; Redis is a message broker, not a store for
prompts, reports, credentials or application results. Beat dispatches persisted
jobs every five seconds, so HTTP requests do not connect to Redis. A reservation
token and atomic compare-and-swap prevent duplicate messages from claiming a job.
Each attempt has a 330-second lease, 270-second soft limit and 300-second hard
limit (requires Linux prefork). Expired leases are recovered, with at most three
attempts. Transient exceptions retry after 15/30 seconds; permanent errors fail
with a generic message. A returned offline model report is still a completed
diagnostic report, not an exception. Recovery depends on Beat, a maintenance
worker, and the database being available. Duplicate computations after a worker
crash/lease expiry are possible; fencing prevents stale writes. This is at-least-once
delivery, not exactly-once execution. No destructive operation is authorized.

## Development installation (Linux / WSL)
1. Install dependencies: `python -m pip install -r requirements.txt`.
2. Stop the old diagnostic worker and wait for running jobs to finish. Inspect
   legacy running rows before cutover; the scheduler deliberately does not
   reclaim rows without leases because they may belong to a live legacy process.
3. Start local Redis: `docker compose -f deployments/redis/compose.yaml up -d`.
4. In the backend's private runtime environment, set:
   ```dotenv
   OPSHUB_DJANGO_UI_ENABLED=1
   OPSHUB_DIAGNOSTIC_BACKEND=celery
   CELERY_BROKER_URL=redis://127.0.0.1:6379/0
   OPSHUB_DISABLE_COLLECTOR=1
   ```
   Follow the [security upgrade guide](SECURITY_UPGRADE.md) before changing signing keys, stored credentials or database roles.
   Use PostgreSQL for multiple workers. If you use containers, loopback refers
   to the container itself; use the private Redis service DNS instead.
5. Run `python manage.py migrate`.
6. Start the following independent processes with identical runtime configuration:
   ```sh
   python manage.py runserver 127.0.0.1:8000
   python manage.py collect_telemetry
   celery -A config worker -Q opshub.diagnostics -n diagnostics@%h --pool=prefork --concurrency=1 --loglevel=INFO
   celery -A config worker -Q opshub.maintenance -n maintenance@%h --pool=prefork --concurrency=1 --loglevel=INFO
   celery -A config beat --loglevel=INFO --schedule=/tmp/opshub-celerybeat-schedule
   ```
   Run only one Beat scheduler per deployment. Do not run
   `run_diagnostics_worker` when Celery is enabled. Start one diagnostic child
   initially to avoid overloading the local model and GPU/CPU.
7. Open /ui/ai/, submit an analysis and watch its status. Only authorized
   staff can submit/read their own reports. The permission is checked again
   inside the existing diagnostic engine entry point.

## Reliability and rollout
- Queued jobs are durable before broker publication; stale dispatch reservations
  are eligible again after 60 seconds. Message expiry is 55 seconds to avoid
  unbounded stale delivery buildup. Redis visibility timeout is 900 seconds,
  longer than the hard execution limit.
- Use a dedicated, authenticated, private Redis instance or managed Redis with TLS
  and CA verification, ACLs, AOF persistence and noeviction. Never expose port
  6379 publicly. Redis database numbers do not provide a security boundary.
- Use the same secret-manager-backed runtime configuration in web, workers and
  collector. Do not bake .env or broker credentials into Docker images.
- Supervisor/systemd/container orchestrator must restart failed processes.
  Set graceful shutdown allowance above the hard limit. Monitor broker health,
  pending job count/age, expired leases, worker restarts and failed attempts.
- Beat and the maintenance queue are mandatory for dispatch/recovery; the AI
  worker alone will not pick up SQL jobs. Scale diagnostics separately.
- For rollback: stop Beat, allow Celery in-flight jobs to drain, stop all Celery
  workers; check for remaining running rows and investigate them before
  switching all processes to `OPSHUB_DIAGNOSTIC_BACKEND=local`. Keep the
  additive database migration. Then start `run_diagnostics_worker`.
- The legacy collector may still have its own automatic-remediation option;
  disable it separately for diagnosis-only deployments.
- Jenkins deployment topology is not changed by this feature. Test a supervised
  multi-process deployment before enabling it on a production host.

## Tests
```sh
python manage.py test apps.dashboard.test_celery_jobs --noinput
```
The Redis transport smoke test uses a disposable Redis instance, a real Celery
consumer and a mocked AI engine. It does not verify Ollama, Chroma or production
failover. Run only with an isolated test Redis database:
```sh
OPSHUB_TEST_REDIS=1 CELERY_BROKER_URL=redis://127.0.0.1:6379/15 python manage.py test apps.dashboard.test_celery_transport --noinput
```


## Phase 2: optional scheduled telemetry and background vector indexing

The previous section describes the original diagnostic-only topology. Two new
independent switches default to local mode. Configure Chroma and its embedding
model **before** enabling background indexing. Stop the standalone collector,
drain previous workers, install this release, migrate, then restart all
processes with matching environment:

```dotenv
OPSHUB_DIAGNOSTIC_BACKEND=celery
OPSHUB_KNOWLEDGE_BACKEND=celery
OPSHUB_COLLECTOR_BACKEND=celery
OPSHUB_DISABLE_COLLECTOR=1
CELERY_BROKER_URL=redis://127.0.0.1:6379/0
```

Retain the diagnostic and maintenance workers and one Beat from the original
instructions. Do **not** run collect_telemetry in collector Celery mode. Add:

```sh
celery -A config worker -Q opshub.knowledge -n knowledge@%h --pool=prefork --concurrency=1 --loglevel=INFO
celery -A config worker -Q opshub.collector -n collector@%h --pool=prefork --concurrency=1 --loglevel=INFO
```

Both modes are limited to local installations, not the hosted workspace data
plane. Use PostgreSQL with direct connections or session pooling (not PgBouncer
transaction pooling), a private Redis broker, and supervised Linux prefork
workers. The explicit collector mode is independent of OPSHUB_DISABLE_COLLECTOR
(which disables the legacy runserver thread).

### Collection
Beat submits an expiring cycle every five seconds. The collector checks the
persisted next-due timestamp and current configured scrape interval. A PostgreSQL
session advisory lock prevents concurrent cycles in the same database. A killed
process releases its lock; a later cycle can replace the running marker.
Docker/Jenkins/Prometheus/Alertmanager collection and incident synchronization
reuse existing source-specific code. The scheduled task never invokes the legacy
monitor_incident_daemon hook, including when auto_remediate is on. This changes
automatic diagnosis/remediation behavior deliberately. Existing source heartbeats
remain the measure of actual source freshness; a cycle returning does not imply
all integrations are healthy. A 300-second hard limit can interrupt very large
cycles; split by source or tune after measurement if necessary.

### Knowledge
Document content and new index revision/queued state commit atomically. Beat
dispatches pending work via the maintenance queue; Redis messages contain only
document ID and reservation token. SQL status is authoritative. Attempts are
bounded to three, with 30/60-second backoff, 150/180-second soft/hard limits and
210-second execution leases. SQL retrieval remains available during indexing.
New vector IDs include the revision; only matching ready revisions of active
documents/collections are returned. Old and archived vectors are excluded from
retrieval, not immediately physically deleted. Plan offline retention and
garbage collection before large deployments; stale vectors can consume storage
and candidate slots. No destructive rebuild is allowed once versioned indexing
is enabled/used. Vector destination/model changes are blocked via the settings
service; perform a coordinated offline migration if required.

Existing unversioned runbooks can be explicitly queued:
```sh
python manage.py queue_knowledge_index --all
python manage.py queue_knowledge_index --failed
python manage.py queue_knowledge_index --document-id 42
```
Document parsing (including PDF extraction) still occurs synchronously before SQL
persistence. No temporary upload storage, PDF processing queue, Redis cache or
Flower UI is included. REST creation continues returning indexed=false while
queued, with additive index_status/index_chunks fields. No full production
deployment or hosted integration is changed. On rollback, stop Beat and drain
both new queues before selecting local mode; revision-aware local writes continue
to fence stale vectors, but previously queued rows must be drained/requeued
before rollback. Do not downgrade the schema/code while versioned vectors exist.

CI exercises the queue with mocked Chroma, real Redis transport, and a real
PostgreSQL cross-session lock. End-to-end checks against real infrastructure,
Chroma embedding models, concurrent load and worker termination remain necessary.


## Phase 3: one-command private development stack

Use the new root Compose file, not the old single-container Jenkins deployment.
It provisions PostgreSQL, durable Redis broker, separate bounded Redis cache,
one migration service, Gunicorn, five dedicated workers, one Beat and
password-protected Flower. It does not provision Ollama, ChromaDB, Jenkins,
Prometheus, Alertmanager, Docker API or Langfuse. Configure those reachable
external services beforehand. No Docker socket is mounted; Docker data requires
a separately secured, read-only API proxy configured by the operator.

Start from the repository root:
```sh
cp deployments/celery/runtime.env.example .env.runtime
chmod 600 .env.runtime
```
Replace all credential placeholders. Generate the Django key, API key and DB
and Flower passwords using `python -c "import secrets; print(secrets.token_urlsafe(48))"`
(each value independently); generate the Fernet key using
`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
Inject a separate `OPSHUB_DB_ADMIN_PASSWORD` through the deployment environment.
Keep it outside `.env.runtime`. The application uses `DB_PASSWORD` for the
restricted `opshub_runtime` role. For an existing installation follow the
[security upgrade guide](SECURITY_UPGRADE.md) before changing credentials or volumes.

The example disables debug. Use HTTPS ingress for secure session cookies.
Set reachable URLs (localhost inside containers means the container itself).
Validate the configuration without printing credentials before starting.

```sh
docker compose --env-file .env.runtime config --quiet
docker compose --env-file .env.runtime up -d --build
docker compose --env-file .env.runtime ps
docker compose --env-file .env.runtime logs migrate
docker compose --env-file .env.runtime exec web python manage.py createsuperuser
```
Open http://127.0.0.1:8000/ui/ and http://127.0.0.1:5555/ (Flower Basic Auth).
Only loopback ports are published. Redis and Postgres have no host port.
This is a private local evaluation stack, NOT a hardened production deployment:
Redis is unauthenticated on its container network, Flower is a privileged admin
surface, and the legacy API/executor still require security hardening.
For remote/production deployment use private authenticated/TLS broker, TLS
ingress, secrets manager, network policies, backup and monitoring. Never run
multiple Beat instances or the old collectors/workers in parallel.

Readiness /readyz/ checks SQL and Redis broker only; it is not an integration
health or worker-liveness guarantee. Flower shows worker events and task state,
not durable reports. The short-lived telemetry presentation cache stores JSON
only, uses its own Redis instance with 64 MB eviction, expires after five
seconds, and is invalidated after completed scheduled collection cycles.
During cache errors the view queries SQL. A short stale interval is possible
after incident edits or concurrent refresh. No permissions, credentials,
sessions or RAG results are cached. Use a dedicated cache per installation.

### PDF worker
OPSHUB_PDF_ASYNC=1 enables PDF upload from the local Django console with existing
knowledge permissions. A durable SQL job stores up to 25 MB of bytes, one active
upload per user. PDF parser rejects encrypted files, limits pages to 500 and
extracted text to 25 MB; no OCR. Parsing is isolated in its own prefork worker
with 150/180-second soft/hard limits, a 210-second lease, three attempts for
recoverable timeout/crash, and a 768 MB Compose memory limit. Redis carries only
the job ID and token. Completion clears bytes and atomically persists the runbook
and index queue state; permanent failures clear bytes too. Existing REST API
PDF uploads remain synchronous to preserve response compatibility. Keep SQL
storage and backups private; clearing a row is not cryptographic erasure.
Queued files persist during broker outages; drain jobs before disabling mode.
Do not expose the stack to untrusted users.

### Offline vector maintenance
Preview first:
```sh
python manage.py prune_knowledge_vectors --limit 10000
```
To apply, back up SQL and Chroma, stop all web writers, Beat and workers,
resolve any running index/PDF rows, then explicitly run:
```sh
python manage.py prune_knowledge_vectors --apply --confirm-offline --limit 10000
```
With Compose stopped, use `docker compose --env-file .env.runtime run --rm --no-deps web python manage.py prune_knowledge_vectors ...`
while postgres and Chroma remain reachable. Only recognized stale vector IDs are
deleted, in bounded batches; current revision IDs and unknown formats are retained.
The command scans a bounded prefix, so results are not necessarily a complete
collection assessment. It cannot independently verify that external writers
are stopped. Never run apply against a live shared vector store.

CI covers PDF parsing with a generated text PDF, queue state/permission tests,
Redis transport, PostgreSQL transaction tests, prune preview/apply, cache
fallback, and Compose config validation. Full image build/startup and real
external integration/load tests are separate deployment acceptance steps.
