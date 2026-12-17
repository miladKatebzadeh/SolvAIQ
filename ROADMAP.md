# SolvAIQ roadmap

[Overview](README.md) · [Contributing](CONTRIBUTING.md) · [Open starter issues](https://github.com/miladKatebzadeh/backend/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22)

Our immediate goal is for a new contributor to reproduce a small part of an incident investigation locally, change it and verify the result without customer infrastructure. The stages below describe proposed priorities. Release dates and resource requirements are still open.

## Now — Make a first contribution easier

Choose a task by the environment you have available. Follow the issue link to check its current status. If it has closed, use the [open list](https://github.com/miladKatebzadeh/backend/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22).

| Starting point | Example task | How to verify |
| --- | --- | --- |
| Python only | [#67 · Test vector collection counts](https://github.com/miladKatebzadeh/backend/issues/67) | Run the loopback tests without Chroma or model downloads. |
| Django and SQLite | [#66 · Document a port conflict](https://github.com/miladKatebzadeh/backend/issues/66) | Confirm database health on an alternate local port. |
| Django REST Framework | [#68 · Test incident search](https://github.com/miladKatebzadeh/backend/issues/68) | Check matches and empty results with the authenticated fixture. |
| HTML and CSS | [#69 · Skip repeated navigation](https://github.com/miladKatebzadeh/backend/issues/69) | Navigate a local dashboard using only the keyboard. |

The [development guide](docs/development.md) covers the SQLite setup. For a change involving security, follow the [private reporting process](SECURITY.md).

## Next — Reproduce one investigation end to end

- **Synthetic incident.** Provide a small, repeatable example with a failed build and a service alert. A contributor should be able to reset the example and trace each displayed claim to its source without external credentials.
- **Resource measurements.** Record CPU, peak memory and disk use at idle and during that investigation. Publish the commands, environment, enabled services and results before recommending minimum hardware.
- **Self-hosted evaluation.** Rehearse a clean install, backup and restore with disposable data. Document how to verify the restored incident and keep live actions disabled. Start with the [upgrade guide](docs/SECURITY_UPGRADE.md).

## Later — Validate organization boundaries

Before evaluating shared hosting, define which roles may view evidence, edit settings and approve actions. Test with two synthetic organizations and verify isolation across requests, queued work, search results and audit records. Keep independent organizations on separate deployments until those checks and the [release review](docs/HARDENING_RELEASE_GATE.md) are complete.

## Decisions and proposals

The maintainer still needs to select a project license. For larger proposals, [open an issue](https://github.com/miladKatebzadeh/backend/issues/new/choose) describing the workflow, the smallest useful change and how another contributor could verify it. Link existing work where possible.
