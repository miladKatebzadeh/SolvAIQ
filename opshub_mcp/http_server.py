"""Private, stateless Streamable HTTP behind a trusted TLS reverse proxy."""
import logging
import sys
import uuid
from urllib.parse import urlsplit

import anyio
import uvicorn
from starlette.responses import PlainTextResponse
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings

from .config import Config
from .live_config import LiveConfig
from .store import Store
from .server import create_server
from .http_auth import HTTPConfig, JWTVerifier, ScopeResolver, RateBudget, READ

logger = logging.getLogger(__name__)


class RequestCorrelation:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        from .governance import REQUEST_ID
        request_id = str(uuid.uuid4())
        marker = REQUEST_ID.set(request_id)
        async def correlated_send(message):
            if message['type'] == 'http.response.start':
                message['headers'] = [*message.get('headers', []), (b'x-request-id', request_id.encode('ascii'))]
            await send(message)
        try:
            return await self.app(scope, receive, correlated_send)
        finally:
            REQUEST_ID.reset(marker)


class RequestGate:
    """Limit all HTTP traffic before SDK authentication, including slow bodies."""
    def __init__(self, app, resource):
        self.app = app
        self.host = urlsplit(resource).netloc
        self.origin = 'https://' + self.host
        self.rate = RateBudget(30, 120)
        self.concurrent = None

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        headers = scope.get('headers', [])
        def values(key):
            return [value for name, value in headers if name.lower() == key]
        async def reject(status, text, extra=None):
            return await PlainTextResponse(text, status_code=status, headers=extra)(scope, receive, send)
        if values(b'host') != [self.host.encode('ascii')]:
            return await reject(421, 'Invalid Host')
        if values(b'origin') not in ([], [self.origin.encode('ascii')]):
            return await reject(403, 'Invalid Origin')
        if len(values(b'authorization')) > 1 or scope.get('query_string'):
            return await reject(400, 'Invalid request')
        if not self.rate.take():
            return await reject(429, 'Request rate exceeded', {'Retry-After': '1'})
        if self.concurrent is None:
            self.concurrent = anyio.CapacityLimiter(8)
        try:
            self.concurrent.acquire_nowait()
        except anyio.WouldBlock:
            return await reject(429, 'Concurrent request limit exceeded', {'Retry-After': '1'})
        try:
            # Bound receipt of POST bodies without cancelling synchronous provider calls mid-flight.
            # Read at most 64 KiB before starting the SDK handler. Limit the
            # whole body reception, not merely the interval between chunks.
            if scope['method'] == 'POST':
                body = bytearray()
                try:
                    with anyio.fail_after(5):
                        while True:
                            message = await receive()
                            if message['type'] != 'http.request':
                                return
                            body.extend(message.get('body', b''))
                            if len(body) > 65536:
                                return await reject(413, 'Request body too large')
                            if not message.get('more_body', False):
                                break
                except TimeoutError:
                    return await reject(408, 'Request body timeout')
                delivered = False
                async def bounded_receive():
                    nonlocal delivered
                    if not delivered:
                        delivered = True
                        return {'type': 'http.request', 'body': bytes(body), 'more_body': False}
                    return await receive()
                return await self.app(scope, bounded_receive, send)
            return await self.app(scope, receive, send)
        finally:
            self.concurrent.release()


def create_http_app(database, live_config, config, governance_config=None):
    resolver = ScopeResolver(config, database, live_config)
    from .governance import Governance
    governance = Governance(governance_config, config, resolver) if governance_config is not None else None
    parsed = urlsplit(config.resource)
    origin = 'https://' + parsed.netloc
    server = create_server(None, None, resolver=resolver, governance=governance,
        enable_live=bool(live_config.bindings),
        enable_workflow=bool(governance_config and governance_config.workflow_enabled),
        token_verifier=JWTVerifier(config), auth=AuthSettings(
            issuer_url=config.issuer, resource_server_url=config.resource,
            validate_token_resource=True, required_scopes=[READ]),
        stateless_http=True, json_response=True, max_request_body_size=65536,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
            allowed_hosts=[parsed.netloc], allowed_origins=[origin]))
    app = server.streamable_http_app()
    # Prevent automatic slash redirects from advertising the proxy's cleartext URL.
    app.router.redirect_slashes = False
    gate = RequestGate(app, config.resource)
    return RequestCorrelation(gate) if governance_config is not None else gate


def main():
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    try:
        database = Config.from_env()
        config = HTTPConfig.from_env(database.incident_ids)
        live_config = LiveConfig.from_env(database.incident_ids)
        with Store(database).cursor() as cursor:
            cursor.execute('SELECT id FROM public.incidents_incident LIMIT 0')
        from .governance import GovernanceConfig
        governance = GovernanceConfig.from_env(config, database)
        import os
        if os.getenv('OPSHUB_MCP_WORKFLOW_ENABLED') == '1' and governance is None:
            raise ValueError('Workflow status requires MCP governance.')
        if governance and governance.workflow_enabled:
            with Store(database).cursor() as cursor:
                cursor.execute('SELECT plan_id FROM public.opshub_mcp_workflow_status LIMIT 0')
        app = create_http_app(database, live_config, config, governance)
    except (ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    # Never listen on a public interface. The local proxy terminates HTTPS,
    # preserves the canonical Host and forwards Authorization unchanged.
    uvicorn.run(app, host='127.0.0.1', port=config.port, proxy_headers=False,
        access_log=False, timeout_keep_alive=5, limit_concurrency=32)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
