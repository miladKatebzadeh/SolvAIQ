"""Explicit deployment scope. Never load Django settings or legacy .env files."""
import os
from dataclasses import dataclass

from psycopg2.extensions import parse_dsn


@dataclass(frozen=True)
class Config:
    dsn: str
    incident_ids: tuple[int, ...]

    @classmethod
    def from_env(cls):
        if os.environ.get('OPSHUB_MCP_ENABLED') != '1':
            raise ValueError('Set OPSHUB_MCP_ENABLED=1 to enable the local server.')
        if os.environ.get('OPSHUB_WORKSPACE_ID'):
            raise ValueError('Hosted workspace mode is unsupported.')
        dsn = os.environ.get('OPSHUB_MCP_DB_DSN', '')
        try:
            parsed = parse_dsn(dsn)
        except Exception:
            raise ValueError('Invalid MCP database configuration.') from None
        if not all(parsed.get(key) for key in ('host', 'dbname', 'user')):
            raise ValueError('Set an explicit MCP database host, dbname and reader user.')
        try:
            raw = os.environ.get('OPSHUB_MCP_INCIDENT_IDS', '').split(',')
            if not 1 <= len(raw) <= 100 or any(not item.strip().isascii() or not item.strip().isdigit() for item in raw):
                raise ValueError
            ids = tuple(sorted({int(item.strip()) for item in raw}))
            if not all(1 <= pk <= 9223372036854775807 for pk in ids):
                raise ValueError
        except ValueError:
            raise ValueError('Set OPSHUB_MCP_INCIDENT_IDS to 1–100 explicit positive incident IDs.') from None
        return cls(dsn, ids)
