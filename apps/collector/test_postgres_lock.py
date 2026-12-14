"""Actual PostgreSQL session lock test; SQLite runs skip it."""
from concurrent.futures import ThreadPoolExecutor
from unittest import skipUnless

from django.db import connection, connections
from django.test import TransactionTestCase

from .celery_cycle import collection_lock


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL')
class PostgreSQLCollectorLockTests(TransactionTestCase):
    def test_other_database_session_cannot_claim_cycle_until_release(self):
        def contender():
            try:
                with collection_lock() as session:
                    return session is not None
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with collection_lock() as first:
                self.assertIsNotNone(first)
                self.assertFalse(executor.submit(contender).result(timeout=10))
            self.assertTrue(executor.submit(contender).result(timeout=10))
