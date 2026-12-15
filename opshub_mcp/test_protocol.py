"""Integration tests against a disposable migrated PostgreSQL database only."""
import json
import os
import sys
import unittest
from pathlib import Path

import anyio
import psycopg2
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .config import Config
from .store import Store


@unittest.skipUnless(os.environ.get('OPSHUB_MCP_TEST') == '1', 'Requires isolated PostgreSQL fixture')
class ProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Use an isolated database created by CI, never a deployment database.
        admin = psycopg2.connect(os.environ['OPSHUB_MCP_TEST_ADMIN_DSN'])
        try:
            with admin:
                with admin.cursor() as c:
                    ids = []
                    for i, (source, resource) in enumerate([('docker', 'api'), ('jenkins', 'build'),
                            ('prometheus', 'alert'), ('docker', 'private')]):
                        c.execute("""
                            INSERT INTO public.incidents_incident
                            (fingerprint,source,resource,title,description,severity,status,owner,
                             first_seen,last_seen,occurrence_count,last_occurrence_key,metadata,created_at,updated_at)
                            VALUES (%s,%s,%s,%s,'SECRET description','high','open','',now(),now(),1,'','{}',now(),now())
                            RETURNING id
                        """, (f'mcp-fixture-{i}', source, resource, f'Fixture {i}'))
                        ids.append(c.fetchone()[0])
                    cls.docker, cls.jenkins, cls.prometheus, cls.denied = ids
                    c.execute("INSERT INTO public.collector_sourceheartbeat(source,last_success) VALUES ('docker',now()),('jenkins',now()),('prometheus_alerts',now())")
                    c.execute("""
                        INSERT INTO public.docker_metrics(container_name,status,cpu_percent,mem_usage_mb,oom_killed,
                            raw_stats,container_logs,restart_count,timestamp,resolved,remediation_attempted)
                        VALUES ('api','running',10,32,false,'{}','SECRET docker',0,now(),false,false),
                               ('private','exited',0,0,false,'{}','SECRET private',0,now(),false,false)
                    """)
                    c.execute("""
                        INSERT INTO public.jenkins_builds(job_name,build_number,result,duration_ms,estimated_duration_ms,
                            raw_build_info,console_output,remediation_attempted,updated_at)
                        VALUES ('build',12,'FAILURE',100,100,'{}','SECRET Jenkins',false,now())
                    """)
        finally:
            admin.close()

    def test_database_grants_and_read_only_transaction(self):
        dsn = os.environ['OPSHUB_MCP_DB_DSN']
        conn = psycopg2.connect(dsn)
        try:
            with conn.cursor() as c:
                for sql in ("SELECT description FROM public.incidents_incident",
                            "SELECT container_logs FROM public.docker_metrics",
                            "SELECT console_output FROM public.jenkins_builds",
                            "UPDATE public.incidents_incident SET status='resolved' WHERE FALSE"):
                    with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
                        c.execute(sql)
                    conn.rollback()
        finally:
            conn.close()
        with Store(Config(dsn, (self.docker,))).cursor() as c:
            c.execute('SHOW transaction_read_only')
            self.assertEqual(c.fetchone()['transaction_read_only'], 'on')

    def test_real_stdio_discovery_and_calls(self):
        async def run():
            params = StdioServerParameters(command=sys.executable, args=['-m', 'opshub_mcp'],
                cwd=str(Path(__file__).resolve().parent.parent),
                env={'OPSHUB_MCP_DB_DSN': os.environ['OPSHUB_MCP_DB_DSN'], 'OPSHUB_MCP_ENABLED': '1',
                    'OPSHUB_MCP_INCIDENT_IDS': f'{self.docker},{self.jenkins},{self.prometheus}',
                    'OPSHUB_WORKSPACE_ID': ''})
            with anyio.fail_after(30):
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = (await session.list_tools()).tools
                        self.assertEqual({t.name for t in tools}, {
                            'list_incidents', 'get_incident', 'get_source_freshness', 'get_resource_observation'})
                        self.assertTrue(all(t.annotations.readOnlyHint for t in tools))
                        self.assertTrue(all(t.inputSchema for t in tools))

                        async def call(name, args):
                            result = await session.call_tool(name, arguments=args)
                            self.assertFalse(result.isError, str(result.content))
                            self.assertIsNotNone(result.structuredContent)
                            self.assertNotIn('SECRET', json.dumps(result.structuredContent))
                            return result.structuredContent

                        listing = await call('list_incidents', {'limit': 25})
                        self.assertEqual({i['id'] for i in listing['incidents']},
                            {self.docker, self.jenkins, self.prometheus})
                        incident = await call('get_incident', {'incident_id': self.docker})
                        self.assertEqual(incident['resource'], 'api')
                        observation = await call('get_resource_observation', {'incident_id': self.docker})
                        self.assertEqual(observation['observation']['container_name'], 'api')
                        self.assertEqual(observation['observation']['status'], 'running')
                        jenkins = await call('get_resource_observation', {'incident_id': self.jenkins})
                        self.assertEqual(jenkins['observation']['build_number'], 12)
                        prom = await call('get_resource_observation', {'incident_id': self.prometheus})
                        self.assertIsNone(prom['observation'])
                        freshness = await call('get_source_freshness', {'incident_id': self.prometheus})
                        self.assertEqual(len(freshness['heartbeats']), 2)
                        denied = await session.call_tool('get_incident', {'incident_id': self.denied})
                        self.assertTrue(denied.isError)
                        unknown = await session.call_tool('execute_command', {'command': 'invalid'})
                        self.assertTrue(unknown.isError)
                        invalid = await session.call_tool('list_incidents', {'limit': 26})
                        self.assertTrue(invalid.isError)
        anyio.run(run)


    def test_live_tool_via_real_stdio_and_http_fixture(self):
        from http.server import ThreadingHTTPServer
        from threading import Thread
        from .test_live import FixtureHandler, CID, entry
        server = ThreadingHTTPServer(('127.0.0.1', 0), FixtureHandler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

        async def run():
            params = StdioServerParameters(command=sys.executable, args=['-m', 'opshub_mcp'],
                cwd=str(Path(__file__).resolve().parent.parent), env={
                    'OPSHUB_MCP_DB_DSN': os.environ['OPSHUB_MCP_DB_DSN'],
                    'OPSHUB_MCP_ENABLED': '1', 'OPSHUB_WORKSPACE_ID': '',
                    'OPSHUB_MCP_INCIDENT_IDS': str(self.docker),
                    'OPSHUB_MCP_LIVE_ENABLED': '1', 'OPSHUB_MCP_ALLOW_LOOPBACK_HTTP': '1',
                    'OPSHUB_MCP_DOCKER_URL': f'http://127.0.0.1:{server.server_port}',
                    'OPSHUB_MCP_LIVE_BINDINGS': json.dumps({
                        str(self.docker): entry('docker', 'api', {'container_id': CID})})})
            with anyio.fail_after(30):
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = (await session.list_tools()).tools
                        self.assertEqual(len(tools), 5)
                        live = next(t for t in tools if t.name == 'get_live_observation')
                        self.assertTrue(live.annotations.openWorldHint)
                        result = await session.call_tool('get_live_observation', {'incident_id': self.docker})
                        self.assertFalse(result.isError, str(result.content))
                        self.assertTrue(result.structuredContent['observation']['running'])
                        self.assertNotIn('SECRET', json.dumps(result.structuredContent))
                        denied = await session.call_tool('get_live_observation', {'incident_id': self.denied})
                        self.assertTrue(denied.isError)
        anyio.run(run)


    def test_internal_client_real_protocol_scoped_child_and_job(self):
        from unittest.mock import patch
        from apps.mcp.standard_client import child_config, collect
        scope = {'source': 'docker', 'resource': 'api', 'status': 'open',
            'severity': 'high', 'occurrences': 1}
        env = {'OPSHUB_MCP_ENABLED': '1', 'OPSHUB_MCP_INCIDENT_IDS': f'{self.docker},{self.jenkins}',
            'OPSHUB_MCP_LIVE_ENABLED': '0', 'OPSHUB_WORKSPACE_ID': '',
            'DJANGO_SECRET_KEY': 'not-for-child', 'OPSHUB_MCP_JENKINS_TOKEN': 'not-for-child'}
        with patch.dict(os.environ, env):
            child, provider = child_config(self.docker, scope)
            self.assertEqual(child['OPSHUB_MCP_INCIDENT_IDS'], str(self.docker))
            self.assertIsNone(provider)
            self.assertNotIn('DJANGO_SECRET_KEY', child)
            self.assertNotIn('OPSHUB_MCP_JENKINS_TOKEN', child)
            self.assertEqual(collect(self.denied, scope)['status'], 'not_configured')
            bundle = collect(self.docker, scope)
            self.assertEqual(bundle['status'], 'ok')
            self.assertEqual(bundle['observations']['get_resource_observation']['status'], 'running')
            self.assertNotIn('SECRET', json.dumps(bundle))
            self.assertEqual(collect(self.docker, {**scope, 'occurrences': 2})['status'], 'unavailable')

            # Exercise the real worker entry point with only LLM inference mocked.
            import django
            os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
            django.setup()
            from django.contrib.auth import get_user_model
            from django.test import override_settings
            from apps.dashboard.models import DiagnosticJob
            from apps.dashboard.diagnostic_jobs import diagnose_job
            from apps.incidents.models import Incident
            operator = get_user_model().objects.create_superuser('mcp-ci-operator', password='ci-only')
            job = DiagnosticJob.objects.create(owner=operator, incident=Incident.objects.get(pk=self.docker),
                question='Analyze failure')
            with override_settings(OPSHUB_DJANGO_UI_ENABLED=True, OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True,
                    OPSHUB_DIAGNOSTIC_MCP_ENABLED=True), patch(
                    'apps.dashboard.diagnostic_jobs.diagnose', return_value={'engine_status': 'offline'}) as diagnose:
                report = diagnose_job(job.pk)
            self.assertEqual(report['mcp_evidence']['status'], 'ok')
            self.assertFalse(diagnose.call_args.kwargs['allow_remediation'])
            self.assertEqual(diagnose.call_args.kwargs['mcp_evidence'], report['mcp_evidence'])
