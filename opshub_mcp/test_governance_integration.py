"""Disposable CI PostgreSQL and Redis only."""
import os
import unittest
import uuid

import psycopg2
from redis import Redis

from .governance import AuditWriter, QUOTA_SCRIPT


@unittest.skipUnless(os.getenv('OPSHUB_MCP_TEST')=='1','Requires isolated test services')
class GovernanceIntegrationTests(unittest.TestCase):
    def test_real_insert_only_role_and_quota_shared_across_connections(self):
        dsn = os.environ['OPSHUB_MCP_TEST_AUDIT_DSN']
        call = uuid.uuid4()
        writer = AuditWriter(dsn)
        writer.append(call,'alpha','get_incident',42,'started')
        writer.append(call,'alpha','get_incident',42,'success',duration=5)
        with psycopg2.connect(dsn) as conn:
            with conn.cursor() as cursor:
                for sql in ['SELECT * FROM public.audit_mcpcallevent',
                        "UPDATE public.audit_mcpcallevent SET phase='error' WHERE FALSE",
                        'DELETE FROM public.audit_mcpcallevent WHERE FALSE',
                        'SELECT id FROM public.incidents_incident']:
                    with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
                        cursor.execute(sql)
                    conn.rollback()
        with psycopg2.connect(os.environ['OPSHUB_MCP_TEST_ADMIN_DSN']) as conn:
            with conn.cursor() as cursor:
                cursor.execute('SELECT phase FROM public.audit_mcpcallevent WHERE call_id=%s ORDER BY created_at',
                    (str(call),))
                self.assertEqual(cursor.fetchall(),[('started',),('success',)])
        url = os.environ['OPSHUB_MCP_TEST_QUOTA_REDIS']
        with Redis.from_url(url) as first, Redis.from_url(url) as second:
            key = 'opshub:test:'+str(uuid.uuid4())
            try:
                self.assertEqual(first.eval(QUOTA_SCRIPT,1,key,2),1)
                self.assertEqual(second.eval(QUOTA_SCRIPT,1,key,2),1)
                self.assertEqual(first.eval(QUOTA_SCRIPT,1,key,2),0)
                self.assertGreater(first.ttl(key),0)
            finally:
                first.delete(key)
