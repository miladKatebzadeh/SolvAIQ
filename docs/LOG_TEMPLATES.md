# Phase 9.4 — Docker log templates

Install the optional dependency in a dedicated Django command environment
with the project's normal dependencies and database access. Drain3 pins older
cachetools and jsonpickle versions. Check compatibility before use.

```sh
python -m pip install -r requirements-drain3.txt
python -m pip check
python manage.py mine_log_templates --container web --recent 5
```

The command makes one read-only query for the latest DockerMetric row by
ID for that exact container name. Check observed_at for staleness. There is
no new migration, collector change, model persistence, alert or remediation.

The collector requests 20 lines. The command considers up to 32,768 trailing
characters, 20 nonblank lines, 2,048 characters per line and 64 tokens per
line. The truncated flag covers command-side limits only. Drain3 receives
lowercase allowlisted technical terms and fixed placeholders. Unknown words,
IDs and addresses can collapse into the same pattern. Treat output as
operational data. Error tags use a small English keyword list.

The last N lines (1–19, default 5) are compared to templates learned from
earlier lines in the same snapshot. A frozen Drain3 reference matches each
recent line before separate grouping by match status at similarity 0.8.
Counts cover only the recent lines. A new error candidate has error=true
and status=new. Known means matched. Unclassified means no reference lines.
Novelty is local to this sample, not a historical first occurrence. Repeated
runs can report the same pattern. Missing or failed log collection returns a
command error. No raw log lines or serialized model state are exported.
