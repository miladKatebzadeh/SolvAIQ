# Phase 9.3 — Incident event clustering

Run on demand with the existing Django database. No worker, flag, migration or
additional package is needed. The command reads events without changing
incident state, suppressing notifications or triggering remediation.

```sh
python manage.py cluster_incident_events
python manage.py cluster_incident_events --source docker --resource web --hours 6 --epsilon-seconds 120 --min-samples 4
```

The defaults are 24 hours (1–168), 300 seconds (1–3600) and 3 samples
(2–500). Source and resource filters are optional. Only created, occurrence
and reopened events are eligible. The query takes the latest 500 matches,
breaking timestamp ties by descending ID. When truncated is true, narrow
the window or filter by source and resource. Missing older events can change
cluster boundaries. The row cap bounds Python work, but the database may
scan more rows to find the newest matches.

Within each exact source and resource pair, DBSCAN uses absolute time
distance. A core event has at least min_samples neighbors including itself
within epsilon seconds, with equality included. Connected core events can
span longer than epsilon. A shared border event joins the first reachable
cluster in time and ID order. Blank identities remain unclustered.

The JSON report lists window bounds, parameters, examined count, truncation,
clusters and noise_event_ids. Each cluster includes source, resource, start,
end, count, event_ids and distinct incident_ids. IDs support operator review.
Noise means insufficient density. It may still include critical incidents.
Different conditions on one resource can coincide. Grouping does not
establish causation. Treat resource names and IDs as operational data.
