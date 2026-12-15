"""Bounded standard MCP evidence client for incident-linked diagnostic jobs.

No LLM chooses tools, parameters, executable paths or credentials. The client
uses an independent reader identity and a per-job scoped stdio subprocess.
"""
import json
import logging
import math
import os
import sys
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from celery.exceptions import SoftTimeLimitExceeded

logger = logging.getLogger(__name__)
TIMEOUT_SECONDS = 30
ROOT = Path(__file__).resolve().parents[2]
STORED_TOOLS = ('get_source_freshness', 'get_resource_observation')
SOURCES = {'docker': ('docker',), 'jenkins': ('jenkins',),
    'prometheus': ('prometheus_metrics', 'prometheus_alerts'), 'alertmanager': ('alertmanager',)}
ENUMS = {
    'status': ('created', 'running', 'paused', 'restarting', 'removing', 'exited', 'dead', 'unknown'),
    'health': ('starting', 'healthy', 'unhealthy'),
    'result': ('SUCCESS', 'FAILURE', 'UNSTABLE', 'ABORTED', 'NOT_BUILT'),
    'phase': ('Pending', 'Running', 'Succeeded', 'Failed', 'Unknown'),
    'alert_state': ('firing', 'pending'),
}
FIELDS = {
    'stored_docker': ('status', 'cpu_percent', 'mem_usage_mb', 'oom_killed', 'restart_count', 'timestamp'),
    'stored_jenkins': ('build_number', 'result', 'duration_ms', 'updated_at'),
    'docker': ('status', 'running', 'oom_killed', 'exit_code', 'restart_count', 'health'),
    'jenkins': ('build_number', 'building', 'result', 'duration_ms', 'timestamp_ms'),
    'prometheus': ('sample_present', 'value', 'sample_timestamp', 'alert_state'),
    'kubernetes': ('phase', 'ready', 'container_count', 'restart_count'),
}
BOOLS = {'running', 'oom_killed', 'building', 'sample_present', 'ready'}
DATES = {'timestamp', 'updated_at', 'observed_at', 'last_success'}
NUMBERS = {'cpu_percent', 'mem_usage_mb', 'value', 'sample_timestamp'}


class EvidenceError(ValueError):
    pass


def unavailable(status='unavailable'):
    return {'status': status, 'observations': {}, 'missing': []}


def child_config(incident_id, scope):
    from opshub_mcp.config import Config
    from opshub_mcp.live_config import LiveConfig

    config = Config.from_env()
    if type(incident_id) is not int or incident_id not in config.incident_ids:
        return None, None
    env = {'OPSHUB_MCP_ENABLED': '1', 'OPSHUB_MCP_INCIDENT_IDS': str(incident_id),
        'OPSHUB_MCP_DB_DSN': config.dsn, 'OPSHUB_MCP_LIVE_ENABLED': '0',
        'OPSHUB_WORKSPACE_ID': ''}
    # Do not copy os.environ, Django secrets, broker URLs, or other provider credentials.
    if os.getenv('OPSHUB_MCP_PGPASSFILE'):
        env['PGPASSFILE'] = os.environ['OPSHUB_MCP_PGPASSFILE']
    live = LiveConfig.from_env(config.incident_ids)
    binding = live.bindings.get(incident_id)
    provider = None
    if binding and (binding.source, binding.resource) != (scope['source'], scope['resource']):
        raise EvidenceError('Configured live identity does not match the incident.')
    if binding:
        provider = binding.provider
        endpoint = live.endpoints[provider]
        env.update(OPSHUB_MCP_LIVE_ENABLED='1',
            OPSHUB_MCP_LIVE_BINDINGS=json.dumps({str(incident_id): asdict(binding)}),
            OPSHUB_MCP_ALLOW_LOOPBACK_HTTP=os.getenv('OPSHUB_MCP_ALLOW_LOOPBACK_HTTP', '0'))
        prefix = 'OPSHUB_MCP_' + provider.upper()
        env[prefix + '_URL'] = endpoint.url
        if endpoint.auth:
            env[prefix + '_USER'], env[prefix + '_PASSWORD'] = endpoint.auth
        if endpoint.token:
            env[prefix + '_TOKEN'] = endpoint.token
        if endpoint.ca_file:
            env[prefix + '_CA_FILE'] = endpoint.ca_file
    return env, provider


def scalar(key, value):
    if value is None:
        return None
    if key in ENUMS:
        if not isinstance(value, str) or value not in ENUMS[key]:
            raise EvidenceError
    elif key in BOOLS:
        if type(value) is not bool:
            raise EvidenceError
    elif key in DATES:
        if not isinstance(value, str) or len(value) > 40:
            raise EvidenceError
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise EvidenceError
        return parsed.isoformat()
    elif key in NUMBERS:
        if type(value) not in (int, float) or not math.isfinite(value) or abs(value) > 1e20:
            raise EvidenceError
    elif type(value) is not int or not -(2**63) <= value < 2**63:
        raise EvidenceError
    return value


def project(fields, row):
    if not isinstance(row, dict):
        raise EvidenceError
    return {key: scalar(key, row.get(key)) for key in fields}


def confirm_incident(data, incident_id, scope):
    if (not isinstance(data, dict) or type(data.get('id')) is not int
            or data['id'] != incident_id or data.get('source') != scope['source']
            or data.get('resource') != scope['resource']
            or data.get('status') != scope['status']
            or data.get('severity') != scope['severity']
            or type(data.get('occurrence_count')) is not int
            or data['occurrence_count'] != scope['occurrences']):
        raise EvidenceError


def normalize(name, data, incident_id, scope, provider):
    if not isinstance(data, dict) or type(data.get('incident_id')) is not int or data['incident_id'] != incident_id:
        raise EvidenceError
    source = scope['source']
    if name == 'get_source_freshness':
        rows = data.get('heartbeats')
        expected = SOURCES[source]
        if not isinstance(rows, list) or len(rows) != len(expected):
            raise EvidenceError
        found = {}
        for row in rows:
            key = row.get('source') if isinstance(row, dict) else None
            if key not in expected or key in found:
                raise EvidenceError
            found[key] = project(('last_success', 'age_seconds'), row)
        return found
    if name == 'get_resource_observation':
        if data.get('source') != source or data.get('resource') != scope['resource']:
            raise EvidenceError
        row = data.get('observation')
        if row is None:
            return None
        identity = {'docker': 'container_name', 'jenkins': 'job_name'}.get(source)
        if not identity or not isinstance(row, dict) or row.get(identity) != scope['resource']:
            raise EvidenceError
        return project(FIELDS['stored_' + source], row)
    if name == 'get_live_observation' and provider in FIELDS and not provider.startswith('stored_'):
        if data.get('provider') != provider or not data.get('observed_at'):
            raise EvidenceError
        return {'provider': provider, 'observed_at': scalar('observed_at', data['observed_at']),
            'data': project(FIELDS[provider], data.get('observation'))}
    raise EvidenceError


async def exchange(session, incident_id, scope, provider):
    async def call(name):
        response = await session.call_tool(name, arguments={'incident_id': incident_id})
        if response.isError or not isinstance(response.structuredContent, dict):
            raise EvidenceError
        return response.structuredContent

    await session.initialize()
    tools = (await session.list_tools()).tools
    names = {tool.name for tool in tools}
    required = ('get_incident', *STORED_TOOLS)
    if not set(required).issubset(names):
        raise EvidenceError
    confirm_incident(await call('get_incident'), incident_id, scope)
    observations = {}
    missing = []
    for name in (*STORED_TOOLS, *(('get_live_observation',) if provider else ())):
        if name not in names:
            missing.append(name)
            continue
        try:
            observations[name] = normalize(name, await call(name), incident_id, scope, provider)
        except (EvidenceError, ValueError, TypeError, OverflowError):
            missing.append(name)
    # Reject the entire batch if the incident changed while observations were gathered.
    confirm_incident(await call('get_incident'), incident_id, scope)
    return {'status': 'partial' if missing else 'ok', 'observations': observations, 'missing': missing}


async def run_client(env, provider, incident_id, scope):
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable, args=['-m', 'opshub_mcp'],
        cwd=str(ROOT), env=env)
    # Avoid copying arbitrary server/provider stderr into the worker log.
    with open(os.devnull, 'w') as errlog:
        with anyio.fail_after(TIMEOUT_SECONDS):
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write,
                        read_timeout_seconds=timedelta(seconds=10)) as session:
                    return await exchange(session, incident_id, scope, provider)


def collect(incident_id, scope):
    if os.getenv('OPSHUB_WORKSPACE_ID'):
        return unavailable('not_configured')
    try:
        env, provider = child_config(incident_id, scope)
        if env is None:
            return unavailable('not_configured')
        import anyio
        return anyio.run(run_client, env, provider, incident_id, scope)
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        # Configuration errors, protocol failures and timeouts are deliberately
        # generic; never expose DSNs, provider errors or tool response bodies.
        logger.warning('Standard MCP evidence unavailable for incident %s', incident_id)
        return unavailable()
