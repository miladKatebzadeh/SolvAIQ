"""Subset of Chroma REST v2 used by the knowledge service."""
import http.client
import ipaddress
import json
import re
import os
import ssl
from urllib.parse import quote
from uuid import UUID

_ROOT = '/api/v2/tenants/default_tenant/databases/default_database/collections'
_LIMIT = 16 * 1024 * 1024


class VectorClient:
    def __init__(self, host, port, model):
        if ':' in host:
            host = str(ipaddress.IPv6Address(host))
        elif not re.fullmatch(r'[A-Za-z0-9_.-]+', host):
            raise ValueError('Expected a Chroma hostname')
        if not 1 <= port <= 65535:
            raise ValueError('Invalid Chroma port')
        self.host, self.port, self.model = host, port, model

    def prepare_embeddings(self):
        from .vector_embeddings import encoder
        return encoder(self.model)

    def _request(self, method, path, payload=None, *, missing_ok=False):
        body = None if payload is None else json.dumps(payload, allow_nan=False).encode()
        headers = {'Content-Type': 'application/json'}
        tls = os.getenv('OPSHUB_CHROMA_TLS', '0')
        token = os.getenv('OPSHUB_CHROMA_TOKEN', '').strip()
        if tls == '1':
            context = ssl.create_default_context(cafile=os.getenv('OPSHUB_CHROMA_CA') or None)
            connection = http.client.HTTPSConnection(self.host, self.port, timeout=10, context=context)
            if token:
                if os.getenv('OPSHUB_CHROMA_AUTHORITY') != f'{self.host}:{self.port}':
                    raise ValueError('Unapproved Chroma credential destination')
                headers['Authorization'] = 'Bearer ' + token
        elif tls == '0' and not token and os.getenv('OPSHUB_HARDENED_RUNTIME') != '1':
            connection = http.client.HTTPConnection(self.host, self.port, timeout=10)
        else:
            raise ValueError('Verified Chroma TLS required')
        try:
            connection.request(method, '/api/v2/heartbeat' if path is None else _ROOT + path, body, headers)
            response = connection.getresponse()
            if missing_ok and response.status == 404:
                return None
            if not 200 <= response.status < 300:
                raise RuntimeError(f'Chroma HTTP {response.status}')
            raw = response.read(_LIMIT + 1)
            if len(raw) > _LIMIT:
                raise ValueError('Chroma response exceeds limit')
            return json.loads(raw) if raw else None
        finally:
            connection.close()

    def heartbeat(self):
        return self._request('GET', None)

    def get_or_create_collection(self, name):
        data = self._request('POST', '', {'name': name, 'get_or_create': True})
        return Collection(self, UUID(data['id']))

    def delete_collection(self, name):
        if not name or name in ('.', '..'):
            raise ValueError('Invalid collection name')
        self._request('DELETE', '/' + quote(name, safe=''), missing_ok=True)


class Collection:
    def __init__(self, client, uid):
        self.client = client
        self.prefix = '/' + str(uid) + '/'

    def count(self):
        count = self.client._request('GET', self.prefix + 'count')
        if type(count) is not int or count < 0:
            raise ValueError('Invalid Chroma count')
        return count

    def query(self, *, query_texts, n_results, where=None):
        data = {'query_embeddings': self.client.prepare_embeddings()(query_texts),
                'n_results': n_results, 'include': ['documents', 'metadatas', 'distances']}
        if where:
            data['where'] = where
        return self.client._request('POST', self.prefix + 'query', data)

    def upsert(self, *, ids, documents, metadatas):
        if not ids or len(ids) != len(documents) or len(ids) != len(metadatas):
            raise ValueError('Inconsistent vector batch')
        vectors = self.client.prepare_embeddings()(documents)
        if len(vectors) != len(ids):
            raise ValueError('Embedding count mismatch')
        self.client._request('POST', self.prefix + 'upsert', {
            'ids': ids, 'documents': documents, 'metadatas': metadatas, 'embeddings': vectors})

    def get(self, *, limit, offset, include):
        result = self.client._request('POST', self.prefix + 'get', {
            'limit': limit, 'offset': offset, 'include': include})
        if not isinstance(result['ids'], list) or len(result['ids']) > limit:
            raise ValueError('Invalid vector page')
        return result

    def delete(self, *, ids=None, where=None):
        if bool(ids) == bool(where):
            raise ValueError('Expected exactly one nonempty selector')
        self.client._request('POST', self.prefix + 'delete', {'ids': ids} if ids else {'where': where})
