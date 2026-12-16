# Local Django development

[Back to the docs](README.md) · [How to contribute](../CONTRIBUTING.md)

Use this path for the Django checks and a local health request. It uses SQLite and disables collection. Queue processing, PostgreSQL locking, vector indexing and live integrations need separate setups.

## Prepare a clean checkout

Start in the repository root in a fresh Bash shell with Python 3.12. Use your fork if you plan to push changes. The [README](../README.md) has a dependency-free first test.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-build.txt
python -m pip install -r requirements-dev.txt
```

## Run the Django checks

Use a fresh shell without production credentials. These variables apply to the current shell only. Django reads the environment directly.

```bash
export DJANGO_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export OPSHUB_DISABLE_LAYA=1 OPSHUB_DISABLE_COLLECTOR=1
export DB_ENGINE=django.db.backends.sqlite3
export DB_NAME="$PWD/.venv/opshub-dev.sqlite3"
python manage.py check
python manage.py test config.test_security apps.incidents.test_api --noinput
```

The tests use a temporary test database. Re-run the exports when starting a new shell. The generated key is disposable and unsuitable for persistent credentials.

## Check the local server

```bash
python manage.py migrate
python manage.py runserver 127.0.0.1:8000 --noreload
```

In another terminal run `curl -fsS http://127.0.0.1:8000/api/health/`. Check that the JSON includes `"database": "ok"`. A successful HTTP response can still report a degraded database. Stop the server with Ctrl+C.

The health endpoint has its own access policy. Protected APIs require credentials described in the [security upgrade guide](SECURITY_UPGRADE.md). Do not disable authentication to make a test pass.

## Match a CI failure

- For a model change, run `python manage.py makemigrations --check --dry-run` and inspect unexpected migrations.
- For a failing Django test, use `python manage.py test` followed by the dotted test name from the failure.
- For Redis, PostgreSQL or Compose failures, check the service definitions and commands in the [backend workflow](../.github/workflows/python-syntax.yml). SQLite cannot reproduce PostgreSQL locking behavior.
