# Phase 9.6 — Predictive Docker alerts

Disabled by default. Set the same configuration in the collector and command
environments, then restart the local collector or Celery worker. Example only:

```sh
export OPSHUB_STATISTICAL_ANOMALY_ENABLED=1
export OPSHUB_FORECAST_ENABLED=1
export OPSHUB_PREDICTIVE_ALERTS_ENABLED=1
export OPSHUB_PREDICTIVE_SECONDS=60
export OPSHUB_PREDICTIVE_LIMITS_JSON='{"web":{"cpu_percent":180,"mem_usage_mb":1024}}'
```

Use exact container names and positive finite limits for CPU percent (may
exceed 100 across cores), memory in MiB, or both. Select limits based on
actual capacity. The horizon is 1–3600 seconds. Invalid enabled configuration
blocks Django startup. No new dependency or migration is required after 9.1.

Run `python manage.py predictive_alerts` for active JSON lines. Add
`--container web --include-pending` to inspect first predictions. Times
since, crossing_at and expires_at are Unix seconds. The command filters
expired entries and mismatched configuration. No rows can also mean the
collector is warming up, stale or stopped. Check forecast_docker separately.

For each accepted Docker observation, the [forecast](FORECASTING.md) needs
at least eight timestamped samples and sufficient time span. A future
crossing while the latest reading is below the limit starts a pending
warning. The next consecutive matching prediction activates it if the
previous prediction is still current. A local WARNING log is scheduled once
on activation after database commit. Delivery is best effort. Each metric
is tracked separately. A changed limit or horizon requires confirmation again.

The latest state lives in DockerBaseline.result.predictive_alerts. Expiry
is the earlier of predicted crossing and three median sample intervals.
Updates clear predictions on actual breach, recovery, invalid forecast or
identity reset. Stale entries may remain in storage until the next sample.
Disabling alerts stops publishing and reporting. No historical alert ledger,
remote notifications, incident creation or automated actions are included.
