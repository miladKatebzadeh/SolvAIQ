"""Grant a dedicated Compose runtime login access to migrated Django tables."""
import os
import subprocess
import sys

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import encrypt_password

ROLE = 'opshub_runtime'
MARKER = 'OpsHub dedicated Compose application role v1'


def provision():
    password = os.environ['DB_PASSWORD']
    admin = os.environ['OPSHUB_DB_ADMIN_PASSWORD']
    owner = os.environ['OPSHUB_DB_ADMIN_USER']
    if (os.environ['DB_USER'] != ROLE or owner == ROLE or admin == password
            or min(len(password), len(admin)) < 32
            or any(v.startswith('REPLACE_') for v in (password, admin))):
        raise SystemExit('Set independent database owner and application credentials.')
    params = dict(host=os.environ['DB_HOST'], port=os.environ['DB_PORT'],
                  dbname=os.environ['DB_NAME'], connect_timeout=8)
    with psycopg2.connect(**params, user=owner, password=admin) as db:
        with db.cursor() as cur:
            cur.execute("""SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication
                           OR rolbypassrls OR NOT rolcanlogin OR
                           EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid)
                           OR EXISTS (SELECT 1 FROM pg_database WHERE datdba = r.oid),
                           shobj_description(oid, 'pg_authid')
                           FROM pg_roles r WHERE rolname = %s""", (ROLE,))
            existing = cur.fetchone()
            if existing and (existing[0] or existing[1] != MARKER):
                raise SystemExit('Refusing to adopt a privileged or unmanaged database role.')
            if not existing:
                verifier = encrypt_password(password, ROLE, db, algorithm='scram-sha-256')
                cur.execute('CREATE ROLE opshub_runtime LOGIN NOSUPERUSER NOCREATEDB '
                            'NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %s', (verifier,))
                cur.execute('COMMENT ON ROLE opshub_runtime IS %s', (MARKER,))
    # Verify the supplied credential before applying any migrations.
    with psycopg2.connect(**params, user=ROLE, password=password) as runtime:
        with runtime.cursor() as cur:
            cur.execute("SELECT has_schema_privilege(current_user, 'public', 'CREATE')")
            if cur.fetchone()[0]:
                raise SystemExit('Remove public schema CREATE privileges before proceeding.')
    subprocess.run([sys.executable, 'manage.py', 'migrate', '--noinput'], check=True,
                   env=dict(os.environ, DB_USER=owner, DB_PASSWORD=admin))
    with db, db.cursor() as cur:
        cur.execute('GRANT USAGE ON SCHEMA public TO opshub_runtime')
        cur.execute("""SELECT relname, relkind FROM pg_class
                       WHERE relnamespace = 'public'::regnamespace AND relowner = current_user::regrole
                       AND relkind IN ('r','p','S') AND relname <> 'django_migrations'""")
        for name, kind in cur.fetchall():
            grant = ('GRANT USAGE, SELECT ON SEQUENCE public.{} TO opshub_runtime'
                     if kind == 'S' else
                     'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.{} TO opshub_runtime')
            cur.execute(sql.SQL(grant).format(sql.Identifier(name)))
    db.close()
    runtime.close()


if __name__ == '__main__':
    provision()
