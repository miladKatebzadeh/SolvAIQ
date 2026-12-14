# Durable diagnostic processing with Celery and Redis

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
   Preserve the existing Django signing/credential keys and database configuration.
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
