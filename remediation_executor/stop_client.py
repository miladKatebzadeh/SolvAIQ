"""Read-only private HTTPS stop-state lookup; no cache, redirects or retries."""
import http.client
import ssl
import time
import uuid
from urllib.parse import urlsplit

from .gateway import decode


class StopClient:
    def __init__(self, origin, token, ca_file=None):
        parsed = urlsplit(origin)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.path or parsed.query or parsed.fragment):
            raise ValueError('Dedicated HTTPS origin required')
        if not isinstance(token, str) or not 32 <= len(token) <= 4096 or not all(33 <= ord(c) <= 126 for c in token):
            raise ValueError('Dedicated stop-state credential required')
        self.host, self.port = parsed.hostname, parsed.port or 443
        self.token = token
        self.context = ssl.create_default_context(cafile=ca_file or None)

    def __call__(self):
        conn = None
        started = time.monotonic()
        try:
            conn = http.client.HTTPSConnection(self.host, self.port, timeout=2, context=self.context)
            conn.request('GET', '/api/remediation/stop-state/', headers={
                'Authorization': 'Bearer ' + self.token, 'Accept-Encoding': 'identity',
                'Cache-Control': 'no-cache', 'Connection': 'close'})
            resp = conn.getresponse()
            if resp.status != 200 or resp.getheader('Content-Encoding', 'identity').lower() != 'identity':
                return None
            directives = {part.strip().lower() for part in resp.getheader('Cache-Control', '').split(',')}
            if 'no-store' not in directives or resp.getheader('Age', '0') != '0':
                return None
            body = resp.read(513)
            if len(body) > 512 or time.monotonic() - started > 4:
                return None
            obj = decode(body)
            if not isinstance(obj, dict) or set(obj) != {'epoch'}:
                return None
            value = obj['epoch']
            if isinstance(value, str) and len(value) == 36 and str(uuid.UUID(value)) == value and uuid.UUID(value).version == 4:
                return value
        except (OSError, http.client.HTTPException, ValueError, TypeError, RecursionError):
            return None
        finally:
            if conn is not None:
                conn.close()
        return None
