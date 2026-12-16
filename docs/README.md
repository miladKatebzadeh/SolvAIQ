# OpsHub documentation

[Project overview](../README.md) · [Local development](development.md) · [Contributing](../CONTRIBUTING.md)

## How an investigation fits together

This map shows the responsibilities involved in an investigation. Individual requests can use a subset of these components.

```mermaid
flowchart TD
    Signals[Monitoring and builds] --> Collectors[Collectors]
    Collectors --> Incidents[Incident correlation]
    Incidents --> Context[Diagnostic context]
    Docs[Runbooks and PDFs] --> Retrieval[Knowledge retrieval]
    Retrieval --> Context
    Context --> Review[Operator review]
    Review --> Workflow[Remediation workflow]
```

## Find the right entry point

| Task | Start here |
| --- | --- |
| Trace a request from its URL | [Django routes](../config/urls.py) and [runtime settings](../config/settings.py) |
| Follow an incident through diagnostics | [Incident chat tests](../apps/mcp/tests_incident_chat.py) and [source evidence tests](../apps/mcp/tests_source_evidence.py) |
| Inspect retrieval behavior | [Knowledge tests](../apps/knowledge/tests.py) and [retrieval CI](../.github/workflows/rag-retrieval.yml) |
| Understand background processing | [Compose services](../compose.yaml) and [Celery deployment files](../deployments/celery/) |
| Review execution boundaries | [Standalone gateway](../remediation_executor/) and [security regression tests](../config/test_security.py) |

## Before running the full stack

The [local Compose stack](../compose.yaml) runs the web application, PostgreSQL, Redis, Celery workers, Beat and Flower. Service integrations such as Jenkins and Prometheus are external. The [development walkthrough](development.md) covers a smaller SQLite setup.

1. Read the [security upgrade guide](SECURITY_UPGRADE.md) before changing credentials or migrating data.
2. Review the [hardening release checklist](HARDENING_RELEASE_GATE.md) for staging prerequisites, verification steps and outstanding operational work.
3. Use disposable data for experiments. Keep credentials, database files and rendered Compose configuration out of Git and issue reports.
