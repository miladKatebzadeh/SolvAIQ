"""Deployment-owned connector configuration, separate from Django credentials."""
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

PROVIDERS = ('docker', 'jenkins', 'prometheus', 'kubernetes')
SAFE_SEGMENT = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}\Z')
DNS_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z')
POD_NAME = re.compile(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?\Z')
LABEL = re.compile(r'[a-zA-Z_][a-zA-Z0-9_]{0,127}\Z')


def text(value, maximum=255):
    return isinstance(value, str) and 0 < len(value) <= maximum and all(32 <= ord(c) != 127 for c in value)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate configuration key.')
        result[key] = value
    return result


def origin(value, local=False):
    if not text(value, 512) or any(c.isspace() or c in '%\\' for c in value):
        raise ValueError('Invalid connector URL.')
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' and not (local and parsed.scheme == 'http' and
            parsed.hostname in ('127.0.0.1', '::1'))) or not parsed.hostname:
        raise ValueError('Connector URLs require HTTPS (loopback HTTP is test-only).')
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError('Invalid connector URL.')
    # Allow a fixed deployment prefix (e.g. Jenkins /jenkins), not encoded paths.
    if any(not SAFE_SEGMENT.fullmatch(part) for part in parsed.path.strip('/').split('/') if part) or '//' in parsed.path:
        raise ValueError('Invalid connector path.')
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        raise ValueError('Invalid connector port.')
    return value.rstrip('/')


@dataclass(frozen=True)
class Endpoint:
    url: str
    auth: tuple[str, str] | None = field(default=None, repr=False)
    token: str = field(default='', repr=False)
    ca_file: str = ''


@dataclass(frozen=True)
class Binding:
    provider: str
    source: str
    resource: str
    identity: dict


@dataclass(frozen=True)
class LiveConfig:
    endpoints: dict
    bindings: dict

    @classmethod
    def from_env(cls, allowed_ids):
        if os.getenv('OPSHUB_MCP_LIVE_ENABLED') != '1':
            return cls({}, {})
        try:
            raw = os.getenv('OPSHUB_MCP_LIVE_BINDINGS', '')
            if len(raw) > 65536:
                raise ValueError
            data = json.loads(raw, object_pairs_hook=unique_object)
            if not isinstance(data, dict) or not 1 <= len(data) <= 100:
                raise ValueError
            bindings = {}
            endpoints = {}
            local = os.getenv('OPSHUB_MCP_ALLOW_LOOPBACK_HTTP') == '1'
            for key, item in data.items():
                if not key.isascii() or not key.isdigit() or str(int(key)) != key or int(key) not in allowed_ids:
                    raise ValueError
                binding = parse_binding(item)
                bindings[int(key)] = binding
                provider = binding.provider
                if provider not in endpoints:
                    prefix = 'OPSHUB_MCP_' + provider.upper()
                    url = origin(os.getenv(prefix + '_URL', ''), local)
                    username = os.getenv(prefix + '_USER', '')
                    password = os.getenv(prefix + '_PASSWORD', '')
                    token = os.getenv(prefix + '_TOKEN', '')
                    if bool(username) != bool(password) or (username and token):
                        raise ValueError
                    if any(c in username for c in ':\r\n') or (token and not all(33 <= ord(c) <= 126 for c in token)):
                        raise ValueError
                    if url.startswith('http:') and (username or token):
                        raise ValueError
                    endpoints[provider] = Endpoint(url, (username, password) if username else None,
                        token, os.getenv(prefix + '_CA_FILE', ''))
            return cls(endpoints, bindings)
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            raise ValueError('Invalid MCP live connector configuration; check bindings, URLs and dedicated credentials.') from None


def parse_binding(item):
    if not isinstance(item, dict) or set(item) != {'provider', 'source', 'resource', 'identity'}:
        raise ValueError
    provider, source, resource, identity = (item[k] for k in ('provider', 'source', 'resource', 'identity'))
    if provider not in PROVIDERS or not isinstance(source, str) or not text(resource) or not isinstance(identity, dict):
        raise ValueError
    if provider != 'kubernetes' and source != provider:
        raise ValueError
    if provider == 'docker':
        if set(identity) != {'container_id'} or not isinstance(identity['container_id'], str) or not re.fullmatch('[a-f0-9]{64}', identity['container_id']):
            raise ValueError
    elif provider == 'jenkins':
        if set(identity) != {'build_number'} or type(identity['build_number']) is not int or not 1 <= identity['build_number'] <= 2147483647:
            raise ValueError
        if not all(SAFE_SEGMENT.fullmatch(s) for s in resource.split('/')):
            raise ValueError
    elif provider == 'prometheus':
        if set(identity) != {'labels'}:
            raise ValueError
        labels = identity['labels']
        if not isinstance(labels, dict) or not 3 <= len(labels) <= 20 or labels.get('alertname') != resource or labels.get('alertstate') not in ('firing', 'pending'):
            raise ValueError
        if any(not LABEL.fullmatch(k) or k.startswith('__') or not text(v, 256) for k, v in labels.items()):
            raise ValueError
    else:
        # Explicit deployment association only; no inference from a Docker name.
        if source not in ('docker', 'jenkins', 'prometheus', 'alertmanager') or set(identity) != {'namespace', 'pod', 'uid'}:
            raise ValueError
        if not all(isinstance(v, str) for v in identity.values()):
            raise ValueError
        if not DNS_LABEL.fullmatch(identity['namespace']) or not POD_NAME.fullmatch(identity['pod']) or str(uuid.UUID(identity['uid'])) != identity['uid']:
            raise ValueError
    return Binding(provider, source, resource, identity)
