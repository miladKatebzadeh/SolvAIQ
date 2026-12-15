# Phase 9.5 — Short-term Docker forecasts

Set OPSHUB_STATISTICAL_ANOMALY_ENABLED=1 and OPSHUB_FORECAST_ENABLED=1
in the collector and command environments. Restart the local collector or
Celery worker. Forecasting defaults to off. It adds observed_epoch to each
new valid DockerBaseline history sample. No new migration or package is
needed after phase 9.1. Disable the forecast flag to stop adding timestamps
and disable the command. Existing samples age out normally.

After at least eight consecutive timestamped observations, run

```sh
python manage.py forecast_docker --container web --seconds 60 --cpu-limit 180 --memory-limit-mib 1024
```

Limits are optional operator inputs. The example numbers are illustrative.
Docker CPU can exceed 100 percent across cores. Memory is measured in MiB.
The command reads one baseline and returns JSON. It does not send alerts,
invoke an LLM or change infrastructure.

For each metric the Theil–Sen fit uses the median of pairwise slopes in
actual elapsed seconds and a median intercept at the latest observation.
The prediction is floored at zero. The horizon starts at observed_at and
defaults to 60 seconds (1–3600). A ready report includes target_at, latest,
slope_per_minute and predicted. When supplied, limits distinguish a latest
reading already at or above the limit from a projected exceedance at the
horizon. crossing_seconds is relative to observed_at and is zero if the
fitted line is already at or above the limit.

The input is the last 25 samples at most. Untimed history is excluded.
A container restart or gap over two hours resets the baseline. Warming
means fewer than eight timed samples. Invalid indicates inconsistent data
or timestamps. Stale means the target has passed or the newest observation
is older than three median intervals. Insufficient_span means the horizon
exceeds the measured span. These states omit predictions.

This linear baseline can miss sudden changes, cycles and saturation.
Validate forecast errors on representative workloads before operational use.
