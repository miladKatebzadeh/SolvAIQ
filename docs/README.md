# SolvAIQ documentation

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

## Guides by topic

Start with [local development](development.md) for a first checkout. The numbered phase notes below describe individual features as they evolved. For current credentials and deployment requirements, use the [security upgrade guide](SECURITY_UPGRADE.md).

### Signals and incident analysis

- [Unified signal model](UNIFIED_AIOPS.md) · [Event clustering](EVENT_CLUSTERING.md) · [Topology correlation](TOPOLOGY_CORRELATION.md)
- [Log templates](LOG_TEMPLATES.md) · [Statistical anomalies](STATISTICAL_ANOMALY.md)
- [Forecasting](FORECASTING.md) · [Predictive alerts](PREDICTIVE_ALERTS.md) · [Model evaluation and drift](ML_EVALUATION.md)

### Diagnostics and integrations

- [Incident diagnosis](AUTONOMOUS_INCIDENT_DIAGNOSTICS.md) · [Langfuse trace guide](LANGFUSE_TRACE_GUIDE.md)
- [Knowledge retrieval](ADVANCED_RAG.md) · [MCP integration](STANDARD_MCP.md)

### Operator review and recovery

- [Controlled workflow](CONTROLLED_WORKFLOW.md) · [Remediation controls](SECURE_REMEDIATION.md) · [Human approval policy](SELF_HEALING_POLICY.md)
- [Execution gateway](REMEDIATION_EXECUTION_GATEWAY.md) · [Emergency stop](EMERGENCY_STOP.md)
- [Recovery verification](LIVE_RECOVERY_VERIFICATION.md) · [Rollback handoff](CONTROLLED_ROLLBACK.md) · [End-to-end tests](REMEDIATION_E2E_HARDENING.md)

### Runtime and deployment

- [Django console](DJANGO_UI_MIGRATION.md) · [Celery and Redis](CELERY_REDIS.md) · [Hosted mode](../hosted/README.md)

## Before running the full stack

The [local Compose stack](../compose.yaml) runs the web application, PostgreSQL, Redis, Celery workers, Beat and Flower. Service integrations such as Jenkins and Prometheus are external. The [development walkthrough](development.md) covers a smaller SQLite setup.

1. Read the [security upgrade guide](SECURITY_UPGRADE.md) before changing credentials or migrating data.
2. Review the [hardening release checklist](HARDENING_RELEASE_GATE.md) for staging prerequisites, verification steps and outstanding operational work.
3. Use disposable data for experiments. Keep credentials, database files and rendered Compose configuration out of Git and issue reports.
