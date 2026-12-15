# Phase 9.7 — Correlating incident events across dependencies

Use the local Django management command with the existing
[declared dependency graph](ADVANCED_RAG.md). It requires the Django UI,
controlled workflow and graph retrieval flags, a valid OPSHUB_RAG_GRAPH_JSON
and no OPSHUB_WORKSPACE_ID. Run with trusted operator access to the local
database. No service, package, schema change or scheduled worker is added.

```sh
python manage.py correlate_incident_events --event-id 123 --seconds 300
```

Replace 123 with an IncidentEvent primary key. The anchor and evidence must
be created, occurrence or reopened events. The inclusive lookback is 1–3600
seconds, default 300. The clock is event recording time in the database.
Later events, operator handoffs, status changes and resolution are excluded.

Mapping requires the exact incident source and resource. Starting at the
anchor node, traversal follows outgoing depends_on edges breadth first,
at most two hops and 12 nodes including the root. Each reachable dependency
is checked once, even in cycles. The deterministic first shortest path is
reported. Intermediates need not have recorded an event.

The JSON result is unmapped, no_match or matched. Inspect checked_nodes and
traversal_truncated for coverage. Each matching dependency lists its path
and up to 20 latest events with incident IDs, event IDs, types and seconds
before the anchor. Ties use descending event ID. truncated_nodes lists
dependencies with omitted events. There are at most 12 read queries.
The limits bound returned data, not the number of database rows scanned.

The current graph is applied even to historical events. A match indicates
timing and a declared dependency only. It cannot establish a root cause.
The report excludes event bodies, runbook text and log payloads. It never
writes incidents, suppresses alerts, calls a model or authorizes actions.
