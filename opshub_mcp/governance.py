"""Deployment-owned tool authorization, distributed quotas and durable call events.

Only the authenticated HTTP entrypoint uses this opt-in layer. Never store
tokens, arbitrary arguments, response content, provider errors or raw URLs.
"""
import hashlib
import json
import logging
import os
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import psycopg2
from psycopg2.extensions import parse_dsn
from redis import Redis
from redis.exceptions import RedisError
from mcp.server.auth.middleware.auth_context import get_access_token

from .http_auth import READ, LIVE
from .live_config import unique_object
from .store import StoreError

logger = logging.getLogger(__name__)
TOOLS = frozenset(('list_incidents', 'get_incident', 'get_source_freshness',
    'get_resource_observation', 'get_live_observation', 'get_remediation_status'))
LIVE_TOOL = 'get_live_observation'
WORKFLOW_TOOL = 'get_remediation_status'
WORKFLOW_SCOPE = 'opshub:workflow'
REQUEST_ID = ContextVar('mcp_request_id', default=None)
# Atomic first-request anchored 60s window. Denials do not extend TTL.
QUOTA_SCRIPT = """
local count = redis.call('GET', KEYS[1])
if count and tonumber(count) >= tonumber(ARGV[1]) then return 0 end
local n = redis.call('INCR', KEYS[1])
if n == 1 then redis.call('EXPIRE', KEYS[1], 60) end
return 1
"""


@dataclass(frozen=True)
class ToolPolicy:
    tools: frozenset
    per_minute: int


@dataclass(frozen=True)
class GovernanceConfig:
    dsn: str = field(repr=False)
    redis_url: str = field(repr=False)
    namespace: str
    policies: dict
    workflow_enabled: bool = False

    @classmethod
    def from_env(cls, http, database):
        if os.getenv('OPSHUB_MCP_GOVERNANCE_ENABLED') != '1':
            return None
        try:
            dsn = os.environ['OPSHUB_MCP_AUDIT_DSN']
            audit = parse_dsn(dsn)
            reader = parse_dsn(database.dsn)
            if not all(audit.get(k) for k in ('host', 'dbname', 'user')) or audit['user'] == reader['user']:
                raise ValueError
            url = os.environ['OPSHUB_MCP_GOVERNANCE_REDIS_URL']
            parsed = urlsplit(url)
            if (parsed.scheme not in ('redis', 'rediss') or not parsed.hostname
                or parsed.query or parsed.fragment):
                raise ValueError
            namespace = hashlib.sha256((http.issuer + '|' + http.resource).encode()).hexdigest()[:32]
            raw = os.environ['OPSHUB_MCP_TOOL_POLICIES']
            if len(raw) > 65536:
                raise ValueError
            policies = json.loads(raw, object_pairs_hook=unique_object)
            if not isinstance(policies, dict) or set(policies) != set(http.clients):
                raise ValueError
            workflow_enabled = os.getenv('OPSHUB_MCP_WORKFLOW_ENABLED') == '1'
            result = {}
            for client, row in policies.items():
                if not isinstance(row, dict) or set(row) != {'tools', 'per_minute'}:
                    raise ValueError
                names, rate = row['tools'], row['per_minute']
                if (not isinstance(names, list) or any(not isinstance(n, str) or n not in TOOLS for n in names)
                    or len(names) != len(set(names)) or type(rate) is not int or not 1 <= rate <= 120
                    or (LIVE_TOOL in names and not http.clients[client].allow_live)
                    or (WORKFLOW_TOOL in names and not workflow_enabled)):
                    raise ValueError
                result[client] = ToolPolicy(frozenset(names), rate)
            return cls(dsn, url, namespace, result, workflow_enabled)
        except (ValueError, KeyError, TypeError, RecursionError, psycopg2.Error):
            raise ValueError('Invalid MCP governance configuration.') from None


class AuditWriter:
    def __init__(self, dsn):
        self.dsn = dsn

    def append(self, call_id, client, tool, incident_id, phase, reason='', duration=0):
        conn = None
        try:
            conn = psycopg2.connect(self.dsn, connect_timeout=3, application_name='opshub-mcp-audit',
                options='-c statement_timeout=2000 -c lock_timeout=1000 -c search_path=pg_catalog')
            with conn:
                with conn.cursor() as cursor:
                    cursor.execute('SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls '
                        'FROM pg_catalog.pg_roles WHERE rolname=current_user')
                    role = cursor.fetchone()
                    if role is None or any(role):
                        raise StoreError('MCP audit requires an unprivileged writer.')
                    cursor.execute("""
                        INSERT INTO public.audit_mcpcallevent
                        (id,call_id,request_id,client_id,tool,incident_id,phase,reason,duration_ms,created_at)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp())
                    """,
                        (str(uuid.uuid4()), str(call_id), REQUEST_ID.get(), client, tool, incident_id, phase, reason, duration))
        except psycopg2.Error:
            logger.error('MCP audit write unavailable.')
            raise StoreError('MCP audit unavailable; tool access denied.') from None
        finally:
            if conn is not None:
                conn.close()


class Governance:
    def __init__(self, config, http, resolver, *, audit=None, redis=None):
        self.config, self.http, self.resolver = config, http, resolver
        self.audit = audit if audit is not None else AuditWriter(config.dsn)
        self.redis = redis if redis is not None else Redis.from_url(config.redis_url,
            socket_timeout=1, socket_connect_timeout=1)

    def invoke(self, tool, incident_id, operation):
        token = get_access_token()
        if token is None or token.client_id not in self.config.policies:
            raise StoreError('Authenticated client required.')
        client = token.client_id
        policy = self.config.policies[client]
        client_policy = self.http.clients[client]
        authorized_id = incident_id if type(incident_id) is int and incident_id in client_policy.incident_ids else None
        call_id = uuid.uuid4()
        start = time.monotonic()

        def event(phase, reason=''):
            self.audit.append(call_id, client, tool, authorized_id, phase, reason,
                min(2147483647, int((time.monotonic() - start) * 1000)))

        reason = None
        if (READ not in token.scopes or token.resource != self.http.resource
            or token.expires_at is None or token.expires_at <= time.time()):
            reason = 'token_scope'
        elif tool not in policy.tools:
            reason = 'tool_policy'
        elif tool != 'list_incidents' and authorized_id is None:
            reason = 'incident_scope'
        elif tool == LIVE_TOOL and (LIVE not in token.scopes or not client_policy.allow_live):
            reason = 'live_scope'
        elif tool == WORKFLOW_TOOL and (not self.config.workflow_enabled or WORKFLOW_SCOPE not in token.scopes):
            reason = 'workflow_scope'
        if reason:
            event('denied', reason)
            raise StoreError('MCP tool access denied.')
        key = 'opshub:mcp:quota:' + self.config.namespace + ':' + hashlib.sha256(client.encode()).hexdigest()
        try:
            allowed = self.redis.eval(QUOTA_SCRIPT, 1, key, policy.per_minute) == 1
        except RedisError:
            event('denied', 'quota_unavailable')
            raise StoreError('MCP quota unavailable; tool access denied.') from None
        if not allowed:
            event('denied', 'rate_limit')
            raise StoreError('MCP tool rate limit exceeded.')
        # Record admission before querying data. Never return a result if the
        # terminal audit event cannot be committed.
        event('started')
        try:
            output = operation(self.resolver(live=tool == LIVE_TOOL, local_limit=False))
        except Exception:
            event('error', 'operation_failed')
            raise StoreError('MCP operation unavailable.') from None
        event('success')
        return output
