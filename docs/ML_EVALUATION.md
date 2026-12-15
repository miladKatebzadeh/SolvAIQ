# Phase 9.8 — Docker model evaluation and input drift

## Evaluate a stored baseline

With OPSHUB_STATISTICAL_ANOMALY_ENABLED=1, run

```sh
python manage.py evaluate_telemetry --container web
```

This reads one DockerBaseline and returns JSON. Check observed_at for
freshness. At most 25 samples are stored. Enable OPSHUB_FORECAST_ENABLED
in the collector to timestamp new samples. Stored observations have no
verified anomaly labels, so they support drift and, when timed, forecast
evaluation only. No new schema or package is required.

## Replay independently labeled observations

```sh
python manage.py evaluate_telemetry --stdin-json < observations.json
```

Supply a JSON array of 1–500 records (at most 262144 characters) for one
container identity in chronological order. Example record:

```json
{"cpu_percent":35.2,"mem_usage_mb":450,"observed_epoch":1789990000,"anomaly":false}
```

Use nonnegative finite CPU percentages and memory MiB. Optional timestamps
are Unix seconds. Consecutive timed samples must increase with gaps at most
two hours. Split different container lifetimes into separate replays.
The optional boolean anomaly should be an independent operator judgment
about either metric at this observation. Do not reuse detector decisions as
labels. Offline replay does not write samples or enable live detection.

- **Classification** replays the combined Z-score/EWMA detector and the
  Isolation Forest independently. Only labeled points from sample 25 onward
  count. A constant reference excludes the forest decision. Compare scored
  counts before comparing precision, recall and F1. Undefined ratios are
  null. TP, FP, TN and FN count positives and negatives by predicted outcome.
- **Forecast** uses the actual next observation interval (1–3600 seconds)
  as the horizon and fits only preceding data. At least eight consecutive
  timed samples and sufficient span are required. MAE and RMSE for Theil–Sen
  and persistence (repeat the latest value) use identical targets, in CPU
  percentage points and MiB. No eligible targets yields null errors.
- **Drift** compares the newest two adjacent equal windows of up to 100
  samples each, ignoring an unmatched oldest point. Each needs at least 10
  values. The two-sample Kolmogorov–Smirnov distance is the maximum absolute
  difference between empirical cumulative distributions. Mean change is
  recent minus reference. The default flag at distance >= 0.60 is a heuristic
  for review. A shift can reflect ordinary workload changes. It alone cannot
  establish a loss of model accuracy.

## Monitor during collection

Set OPSHUB_DRIFT_ENABLED=1 alongside statistical collection and restart the
collector or Celery worker. The flag defaults to off. Each accepted sample
updates DockerBaseline.result.drift independently of anomaly status. Live
windows contain 10–12 points per side. Inspect the latest result with
`python manage.py docker_anomalies --all --container web`. Disabling the
flag removes the drift field on the next accepted sample. On-demand
evaluation remains available. No notification, retraining or incident
action is triggered. Validate the threshold against production workloads.
