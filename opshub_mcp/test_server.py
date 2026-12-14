import os
import unittest
from unittest.mock import patch, MagicMock

from .config import Config
from .store import Store, StoreError


class ConfigTests(unittest.TestCase):
    def test_explicit_scope_and_no_fallback(self):
        env = {'OPSHUB_MCP_ENABLED': '1', 'OPSHUB_MCP_DB_DSN': 'host=localhost dbname=test user=reader',
            'OPSHUB_MCP_INCIDENT_IDS': '17, 42,17'}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(Config.from_env().incident_ids, (17, 42))
            for invalid in ('', '*', '0', '-1', '1,', '9223372036854775808', ','.join(['1']*101)):
                with patch.dict(os.environ, {'OPSHUB_MCP_INCIDENT_IDS': invalid}):
                    with self.assertRaises(ValueError):
                        Config.from_env()
            with patch.dict(os.environ, {'OPSHUB_WORKSPACE_ID': 'workspace'}):
                with self.assertRaises(ValueError):
                    Config.from_env()
            with patch.dict(os.environ, {'OPSHUB_MCP_DB_DSN': ''}):
                with self.assertRaises(ValueError):
                    Config.from_env()
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                Config.from_env()

    def test_denied_scope_never_connects(self):
        store = Store(Config('not used', (17,)))
        with patch('opshub_mcp.store.psycopg2.connect') as connect:
            for tool in (store.get_incident, store.get_source_freshness, store.get_resource_observation):
                for invalid in (18, '17', True):
                    with self.assertRaises(StoreError):
                        tool(invalid)
            for invalid in (0, 26, True):
                with self.assertRaises(StoreError):
                    store.list_incidents(invalid, True)
            connect.assert_not_called()


class DatabaseGuardTests(unittest.TestCase):
    def test_rejects_elevated_database_role(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {'rolsuper': True}
        with patch('opshub_mcp.store.psycopg2.connect', return_value=conn):
            with self.assertRaises(StoreError):
                with Store(Config('not used', (17,))).cursor():
                    self.fail('privileged role accepted')
        conn.set_session.assert_called_once_with(readonly=True, autocommit=False, isolation_level='REPEATABLE READ')
        conn.close.assert_called_once()
