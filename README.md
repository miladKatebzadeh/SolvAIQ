# SolvAIQ

**Investigate infrastructure incidents with the evidence behind each recommendation.**

[![Backend checks](https://github.com/miladKatebzadeh/backend/actions/workflows/python-syntax.yml/badge.svg?branch=master)](https://github.com/miladKatebzadeh/backend/actions/workflows/python-syntax.yml)
[![MCP](https://github.com/miladKatebzadeh/backend/actions/workflows/standard-mcp.yml/badge.svg?branch=master)](https://github.com/miladKatebzadeh/backend/actions/workflows/standard-mcp.yml)
[![Retrieval](https://github.com/miladKatebzadeh/backend/actions/workflows/rag-retrieval.yml/badge.svg?branch=master)](https://github.com/miladKatebzadeh/backend/actions/workflows/rag-retrieval.yml)

[Contribute](CONTRIBUTING.md) · [Roadmap](ROADMAP.md) · [Architecture and docs](docs/README.md) · [Issues](https://github.com/miladKatebzadeh/backend/issues) · [Security](SECURITY.md)

SolvAIQ is a Django application for teams investigating service failures. It brings together monitoring signals, build history and runbooks so an operator can review a diagnosis and decide what to do next.

For existing installations, the `OPSHUB_` environment variables, `opshub_mcp` module, API headers and deployment identifiers retain their existing names for compatibility.

**Development status** — Use synthetic data in an isolated environment. Shared hosting for independent organizations has not been validated. Keep live remediation disabled.

## Follow an incident

Suppose a service starts timing out after a deployment. A contributor can explore the investigation one step at a time.

| Question | Where to look |
| --- | --- |
| What changed around the alert? | [Collectors](apps/collector/) record Jenkins builds, Prometheus alerts and container metrics. |
| Which signals belong together? | [Incidents](apps/incidents/) handles correlation, prioritization and impact analysis. |
| What evidence supports the diagnosis? | [Knowledge retrieval](apps/knowledge/) finds relevant documents. [Diagnostics](apps/mcp/) assembles incident context and source evidence. |
| What should an operator review? | The [dashboard](apps/dashboard/) presents the investigation and remediation workflow. [Audit](apps/audit/) covers activity records. |

## Run your first tests

From a terminal with Git and Python 3.12, try the vector client against a temporary HTTP server on your own machine. No Docker, database, model downloads or service credentials are needed.

```bash
git clone https://github.com/miladKatebzadeh/backend.git solvaiq
cd solvaiq
python3 -m unittest apps.knowledge.test_vector_http -v
```

Look for a final `OK`. Open the [test cases](apps/knowledge/test_vector_http.py) alongside the [client](apps/knowledge/vector_http.py) to see how the client handles a redirect or a malformed response.

## Choose a next step

- **Change the backend** — [Set up Django locally and run focused tests](docs/development.md).
- **Pick a small contribution** — [Browse open good first issues](https://github.com/miladKatebzadeh/backend/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22) and [prepare a pull request](CONTRIBUTING.md).
- **Explore the full stack** — [Review the service map and deployment checks](docs/README.md).

See the [community guidelines](CODE_OF_CONDUCT.md) before participating. The project license is pending. Please clarify reuse terms with the maintainer before redistributing the code.
