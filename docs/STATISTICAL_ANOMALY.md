# Phase 9.1 — Docker telemetry

Run `python manage.py migrate` before enabling
`OPSHUB_STATISTICAL_ANOMALY_ENABLED=1` in the collector and command environment.
Restart the local collector or Celery worker. Default off. No new service or package.
Use `python manage.py docker_anomalies --all --container web` for one name,
or `python manage.py docker_anomalies` for the latest anomalous observations
(up to 100 rows). Check observed_at. Stopped or deleted containers can leave stale
rows. Disabling the flag stops updates and reporting but retains existing rows.

Each container name holds at most 25 paired CPU percent and memory MiB samples.
Missing stats, invalid counter deltas and non-running containers do not advance
the window. Duplicate or older timestamps are ignored. Container ID or restart
count changes and gaps over two hours restart warmup. The table stores no logs.
Removed names remain until cleaned up by the operator.

Samples 1–20 estimate mean and sample standard deviation with a minimum scale
of 1 percentage point or 1 MiB. Sample 25 is scored against that reference.
Starting at the reference mean, apply EWMA with alpha 0.3 to samples 21–25.
Divide the EWMA deviation by scale times sqrt(alpha/(2-alpha) times
(1-(1-alpha)^10)). Absolute scores at least 3 flag a spike or shift.
The two signals can overlap. Windows slide by one valid observation.

These are initial heuristics. Irregular sampling, seasonality and sustained
changes that enter the reference can affect results. Replay representative
data before operational use. No incident creation, LLM input, alerts or actions.
