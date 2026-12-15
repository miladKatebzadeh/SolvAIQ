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

## Phase 9.2 — Isolation Forest

Set both `OPSHUB_STATISTICAL_ANOMALY_ENABLED=1` and
`OPSHUB_ISOLATION_FOREST_ENABLED=1` in the collector and command environments.
Restart the collector or worker. The second flag defaults to off. No additional
migration or dependency is required beyond phase 9.1.

- `python manage.py docker_anomalies --forest` lists forest anomalies.
- `python manage.py docker_anomalies --all --container web` shows both channels
  for web, including the last observation time.
- The default filter and top-level status still use Z-score and EWMA only.

After warmup, each observation uses 64 random isolation trees on the first 20
CPU and memory pairs in the rolling window. Only the path for pair 25 is
built per tree. The four intervening pairs are reserved for the statistical
channel. Each node chooses a varying feature uniformly, then a random cut
between its extrema. Depth is capped at five. A fixed local seed makes repeated
evaluation reproducible. Leaf size n adds the expected path length
c(n) = 2(H_n − 1), where H_n is the nth harmonic number. The score is
2 raised to the negative mean adjusted path length divided by c(20).

The result.isolation_forest field contains a separate status and, when
scorable, a score and threshold. A constant reference yields
`insufficient_variation`. During warmup or on new samples after disabling the
flag, the field is absent. Old rows remain visible with --all until replaced.

The initial 0.60 cutoff is heuristic. Scores are not probabilities. Small
windows can flag normal extremes and cannot distinguish values beyond the
same outermost split. Check false positives and collector latency on realistic
workloads before enabling broadly. No alerts or actions are triggered.
