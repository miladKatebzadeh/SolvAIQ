"""OAuth resource server for a trusted external issuer, machine clients only."""
import json
import os
import re
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.middleware.auth_context import get_access_token
from pydantic import AnyHttpUrl

from .live_config import unique_object, LiveConfig
from .store import Store, StoreError
from .connectors import LiveConnectors

READ = 'opshub:read'
LIVE = 'opshub:live'
MAX_TOKEN_AGE = 900
CLIENT_ID = re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')


def https_url(value, *, resource=False):
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.port == 0 or parsed.username is not None
        or parsed.password is not None or parsed.query or parsed.fragment
        or any(c.isspace() or c in '%\\' for c in value)
        or (resource and parsed.path != '/mcp')):
        raise ValueError('Invalid HTTPS issuer or MCP resource URL.')
    # Require canonical form so token audiences and SDK metadata agree.
    if not parsed.netloc.isascii() or str(AnyHttpUrl(value)) != value:
        raise ValueError('Use canonical HTTPS URL (issuer root needs trailing slash).')
    return value


@dataclass(frozen=True)
class ClientPolicy:
    incident_ids: tuple
    allow_live: bool


@dataclass(frozen=True)
class HTTPConfig:
    issuer: str
    resource: str
    public_key: RSAPublicKey = field(repr=False)
    clients: dict
    port: int = 8765

    @classmethod
    def from_env(cls, incident_ids):
        if os.getenv('OPSHUB_MCP_HTTP_ENABLED') != '1':
            raise ValueError('HTTP MCP is disabled.')
        try:
            issuer = https_url(os.environ['OPSHUB_MCP_HTTP_ISSUER'])
            resource = https_url(os.environ['OPSHUB_MCP_HTTP_RESOURCE'], resource=True)
            key = load_pem_public_key(Path(os.environ['OPSHUB_MCP_HTTP_PUBLIC_KEY']).read_bytes())
            if not isinstance(key, RSAPublicKey) or key.key_size < 2048:
                raise ValueError
            raw = os.environ['OPSHUB_MCP_HTTP_CLIENTS']
            if len(raw) > 65536:
                raise ValueError
            policies = json.loads(raw, object_pairs_hook=unique_object)
            if not isinstance(policies, dict) or not 1 <= len(policies) <= 100:
                raise ValueError
            clients = {}
            for name, row in policies.items():
                if not CLIENT_ID.fullmatch(name) or not isinstance(row, dict) or set(row) != {'incident_ids', 'allow_live'}:
                    raise ValueError
                ids = row['incident_ids']
                if (not isinstance(ids, list) or not 1 <= len(ids) <= 100
                    or any(type(i) is not int or i not in incident_ids for i in ids)
                    or len(set(ids)) != len(ids) or type(row['allow_live']) is not bool):
                    raise ValueError
                clients[name] = ClientPolicy(tuple(sorted(ids)), row['allow_live'])
            port = int(os.getenv('OPSHUB_MCP_HTTP_PORT', '8765'))
            if not 1024 <= port <= 65535:
                raise ValueError
            return cls(issuer, resource, key, clients, port)
        except (ValueError, TypeError, KeyError, OSError, OverflowError, RecursionError):
            raise ValueError('Invalid HTTP MCP issuer, resource, public key or client policy.') from None


class JWTVerifier:
    def __init__(self, config):
        self.config = config

    async def verify_token(self, token):
        try:
            if not isinstance(token, str) or len(token) > 8192:
                return None
            header = jwt.get_unverified_header(token)
            if header.get('alg') != 'RS256' or header.get('typ') not in ('at+jwt', 'application/at+jwt'):
                return None
            claims = jwt.decode(token, self.config.public_key, algorithms=['RS256'],
                audience=self.config.resource, issuer=self.config.issuer,
                options={'require': ['exp', 'iat', 'iss', 'aud', 'sub', 'client_id', 'scope']})
            client = claims['client_id']
            if (not isinstance(client, str) or client not in self.config.clients
                or claims['sub'] != client or claims['aud'] not in (self.config.resource, [self.config.resource])
                or type(claims['iat']) is not int or type(claims['exp']) is not int
                or not 0 < claims['exp'] - claims['iat'] <= MAX_TOKEN_AGE
                or not isinstance(claims['scope'], str) or len(claims['scope']) > 512):
                return None
            scopes = claims['scope'].split()
            return AccessToken(token=token, client_id=client, scopes=scopes,
                expires_at=claims['exp'], resource=self.config.resource, subject=client)
        except (jwt.PyJWTError, TypeError, ValueError, OverflowError, RecursionError):
            return None


class RateBudget:
    """Fixed-size token buckets; no unbounded map keyed by remote input."""
    def __init__(self, capacity, per_minute):
        self.capacity, self.rate = capacity, per_minute / 60
        self.tokens, self.updated = float(capacity), time.monotonic()
        self.lock = Lock()

    def take(self):
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
            self.updated = now
            if self.tokens < 1:
                return False
            self.tokens -= 1
            return True


class ScopeResolver:
    """Build a fresh narrowed store for every tool call, never mutate shared scope."""
    def __init__(self, config, database, live_config):
        self.config, self.database, self.live_config = config, database, live_config
        self.budgets = {name: RateBudget(10, 30) for name in config.clients}

    def __call__(self, *, live=False, local_limit=True):
        token = get_access_token()
        if (token is None or token.client_id not in self.config.clients or READ not in token.scopes
            or token.expires_at is None or token.expires_at <= time.time()
            or token.resource != self.config.resource):
            raise StoreError('Authenticated client scope required.')
        policy = self.config.clients[token.client_id]
        if live and (not policy.allow_live or LIVE not in token.scopes):
            raise StoreError('Live observation is not permitted for this client.')
        if local_limit and not self.budgets[token.client_id].take():
            raise StoreError('Client tool rate limit exceeded.')
        store = Store(replace(self.database, incident_ids=policy.incident_ids))
        if not live:
            return store
        # Do not forward the caller's OAuth token to any upstream provider.
        bindings = {i: b for i, b in self.live_config.bindings.items() if i in policy.incident_ids}
        return LiveConnectors(store, LiveConfig(self.live_config.endpoints, bindings))
