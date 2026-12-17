# Contributing to SolvAIQ

A useful first contribution can be a reproducible bug report, a test or a correction to the setup instructions. Please read the [community guidelines](CODE_OF_CONDUCT.md). For anything sensitive, follow the [security policy](SECURITY.md).

## Pick a small task

Start with [open good first issues](https://github.com/miladKatebzadeh/backend/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22). Each task links to the relevant files and describes how to verify the result. Read the latest comments and check for linked pull requests before choosing one. If you start work, leave a short comment so others can coordinate.

For other ideas, see the [roadmap](ROADMAP.md). Check [open issues](https://github.com/miladKatebzadeh/backend/issues) and [active pull requests](https://github.com/miladKatebzadeh/backend/pulls) for overlapping work. Here are three ways to start.

| Interest | First task | What to include |
| --- | --- | --- |
| Documentation | Walk through the [SQLite setup](docs/development.md) on a clean checkout. | OS, Python version, the step that was unclear and a tested correction |
| Python testing | Read the [vector client tests](apps/knowledge/test_vector_http.py) and identify an uncovered response format. | A small synthetic response and an assertion about the client behavior |
| Incident analysis | Follow an example in the [incident API tests](apps/incidents/test_api.py). | A synthetic timeline and a test of the expected API output |

For a larger change, open an issue describing the use case and proposed scope before investing in the implementation.

## Send a change

1. Fork the repository on GitHub. Clone your fork and create a branch from the latest upstream master.

   ```bash
   git clone https://github.com/YOUR-USERNAME/backend.git solvaiq
   cd solvaiq
   git remote add upstream https://github.com/miladKatebzadeh/backend.git
   git fetch upstream
   git switch -c docs/first-setup upstream/master
   ```

2. Follow the [development guide](docs/development.md) for Django work. For the vector client, run `python3 -m unittest apps.knowledge.test_vector_http -v` from the repository root.
3. Keep each PR focused. Add a regression test for a bug where possible. Use synthetic data and fake providers. Never include production credentials, internal hostnames, customer data or raw incident logs.
4. Stage only the intended files. Inspect `git diff --cached` and run `git diff --cached --check`. Commit and push with `git push -u origin HEAD`.
5. Open a pull request against `miladKatebzadeh/backend:master`. Explain the user-visible result, list commands you ran and mention any checks you could not run. Use redacted screenshots for UI changes.

## Review

Keep discussion focused on the change. If CI fails, inspect the first failing step and share a minimal, sanitized reproduction. For changes involving credentials, permissions, database migrations or remediation, explain compatibility, rollback and how the behavior was tested without live infrastructure.
