"""Cross-boundary tests: real Django workflow, HTTP client and WSGI gateway.

Only network adapters and the Docker provider are replaced. No live sockets,
provider operations, deployment, or automatic remediation.
"""
import io
import json
import sqlite3
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import skipUnless
from unittest.mock import Mock, MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from apps.collector.models import DockerMetric, SourceHeartbeat
from apps.collector.docker_recovery import projection
from apps.incidents.services import incident_fingerprint
from remediation_executor.gateway import Gateway, Ledger
from remediation_executor.stop_client import StopClient
from remediation_executor.wsgi import matching_epoch
from .models import RecoveryCheck, RecoveryEscalation
from .test_remediation_dispatch import CONFIG, LiveFixture
from .test_remediation_preflight import payload
from .test_healing_policy import RULES
from . import remediation_dispatch as live, remediation_gateway as transport
from . import healing_policy, remediation_stop as stop, recovery_escalation as escalation
from .workflow import transition, verify_due, WorkflowConflict

TOKEN = 'g' * 48
READ_TOKEN = 's' * 48


@skipUnless(connection.vendor == 'postgresql', 'Real dispatch and stop-state availability require PostgreSQL')
@override_settings(**{**CONFIG, 'OPSHUB_HEALING_POLICY_ENABLED': True,
                      'OPSHUB_HEALING_POLICY': RULES,
                      'OPSHUB_REMEDIATION_GATEWAY_TOKEN': TOKEN,
                      'OPSHUB_REMEDIATION_STOP_READ_TOKEN': READ_TOKEN})
class RemediationE2ETests(LiveFixture, TestCase):
    fixture_fingerprint = incident_fingerprint('docker', 'api', 'container_healthcheck')

    def setUp(self):
        super().setUp()
        now = timezone.now()
        raw = payload()
        raw['State']['OOMKilled'] = False
        obs = projection(raw, 'a'*64, 'api', now)
        self.metric = DockerMetric.objects.create(container_name='api', status='running',
            restart_count=2, timestamp=now,
            raw_stats={'recovery_inspect': obs, 'health_status': 'unhealthy'})
        SourceHeartbeat.objects.update_or_create(source='docker', defaults={'last_success': now})
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'gateway.db'
        Ledger.initialize(self.path)
        self.provider = Mock()
        self.provider.inspect.side_effect = lambda _: payload()
        self.local_epoch = stop.active_epoch()
        self.remote = StopClient('https://control.example.test', READ_TOKEN)
        self.target = {'source': 'docker', 'kind': 'restart_container', 'resource': 'api',
                       'environment': 'staging', 'container_id': 'a'*64}
        self.app = self.new_gateway()
        self.remote_reads = 0
        self.posts = 0
        self.envelope = None
        self.lose_ack = False
        self.partition = False
        self.remote_patch = patch('remediation_executor.stop_client.http.client.HTTPSConnection',
                                  side_effect=self.control_connection)
        self.remote_patch.start()
        self.addCleanup(self.remote_patch.stop)
        self.session_patch = patch.object(transport.requests, 'Session')
        session = self.session_patch.start()
        self.addCleanup(self.session_patch.stop)
        session.return_value.__enter__.return_value.post.side_effect = self.submit_to_wsgi
        self.observe()
        self.grant = self.approve_live()

    def new_gateway(self):
        return Gateway(token=TOKEN, targets=[self.target], ledger=Ledger(self.path),
            provider=self.provider, enabled_epoch=lambda: matching_epoch(lambda: self.local_epoch, self.remote))

    def control_connection(self, host, port, **kwargs):
        self.assertEqual((host, port), ('control.example.test', 443))
        self.assertEqual(kwargs['timeout'], 2)
        if self.partition:
            raise OSError('simulated partition')
        conn = Mock()
        def request(method, path, headers):
            self.assertEqual(method, 'GET')
            self.assertEqual(path, '/api/remediation/stop-state/')
            self.remote_reads += 1
            response = Client().get(path, HTTP_AUTHORIZATION=headers['Authorization'])
            body = io.BytesIO(response.content)
            result = Mock(status=response.status_code)
            result.getheader.side_effect = lambda key, default=None: response.get(key, default)
            result.read.side_effect = body.read
            conn.getresponse.return_value = result
        conn.request.side_effect = request
        return conn

    def wsgi(self, envelope, headers, app=None):
        raw = json.dumps(envelope).encode()
        env = {'REQUEST_METHOD': 'POST', 'PATH_INFO': '/v1/restart', 'QUERY_STRING': '',
               'CONTENT_TYPE': 'application/json', 'CONTENT_LENGTH': str(len(raw)),
               'HTTP_AUTHORIZATION': headers['Authorization'],
               'HTTP_IDEMPOTENCY_KEY': headers['Idempotency-Key'], 'wsgi.input': io.BytesIO(raw)}
        status, response_headers = [], {}
        def start_response(line, pairs):
            status.append(int(line.split()[0]))
            response_headers.update(pairs)
        data = b''.join((app or self.app)(env, start_response))
        return status[0], response_headers, data

    def submit_to_wsgi(self, url, **kwargs):
        self.assertEqual(url, 'https://restart.example.test/v1/restart')
        self.assertFalse(kwargs['allow_redirects'])
        self.assertTrue(kwargs['verify'])
        self.posts += 1
        self.envelope = kwargs['json']
        self.headers = kwargs['headers']
        code, headers, body = self.wsgi(self.envelope, self.headers)
        if self.lose_ack:
            raise requests.Timeout('simulated lost acknowledgement')
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code, response.headers = code, headers
        response.iter_content.return_value = [body]
        return response

    def dispatch(self):
        return live.dispatch(self.owner, self.plan.pk, self.grant.revision)

    def ledger(self):
        with sqlite3.connect(self.path) as db:
            return db.execute('SELECT status FROM attempts').fetchall()

    def test_complete_policy_to_recovery_and_review(self):
        self.assertTrue(live.available())
        self.assertEqual(healing_policy.evaluate(self.incident, job=self.job)['decision'], 'review_required')
        receipt = self.dispatch()
        self.assertEqual(receipt.status, 'acknowledged')
        self.assertEqual(self.posts, 1)
        self.assertEqual(self.remote_reads, 2)
        self.provider.restart.assert_called_once()
        self.assertEqual(self.ledger(), [('submitted',)])
        self.assertEqual(self.wsgi(self.envelope, self.headers, self.new_gateway())[0], 409)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.state, 'verify')
        check = RecoveryCheck.objects.get(plan=self.plan)
        start = check.report.created_at
        self.incident.status = 'resolved'
        self.incident.resolved_at = start
        self.incident.save(update_fields=['status', 'resolved_at'])
        raw = payload()
        raw['State'].update(OOMKilled=False, Health={'Status': 'healthy'},
            StartedAt=(start+timedelta(seconds=1)).isoformat().replace('+00:00', 'Z'))
        for seconds in (60, 120, 180):
            stamp = start + timedelta(seconds=seconds)
            DockerMetric.objects.filter(pk=self.metric.pk).update(timestamp=stamp, raw_stats={
                'health_status': 'healthy', 'recovery_inspect': projection(raw, 'a'*64, 'api', stamp)})
            with patch('django.utils.timezone.now', return_value=stamp):
                self.assertEqual(verify_due(), 1)
        check.refresh_from_db()
        self.assertEqual(check.status, 'recovered')
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.state, 'verify')
        verifier = get_user_model().objects.create_user('e2e-verifier', is_staff=True)
        verifier.user_permissions.add(Permission.objects.get(codename='verify_remediationplan'))
        with patch('django.utils.timezone.now', return_value=start+timedelta(seconds=181)):
            final = transition(verifier, self.plan.pk, action='pass', expected_state='verify',
                expected_digest=self.plan.digest, note='Independent evidence review')
        self.assertEqual(final.state, 'verification_passed')
        self.provider.restart.assert_called_once()

    def test_lost_ack_preserves_both_fences_and_escalates(self):
        self.lose_ack = True
        receipt = self.dispatch()
        self.assertEqual(receipt.status, 'unknown')
        self.assertEqual(self.ledger(), [('submitted',)])
        self.assertEqual(self.posts, 1)
        self.provider.restart.assert_called_once()
        self.assertFalse(RecoveryCheck.objects.filter(plan=self.plan).exists())
        self.assertEqual(escalation.sweep(), 1)
        self.assertEqual(RecoveryEscalation.objects.get(dispatch=receipt).reason, 'unknown_outcome')
        self.assertEqual(healing_policy.evaluate(self.incident, job=self.job)['reason'],
                         'circuit_open_unresolved_claim')
        self.assertEqual(self.wsgi(self.envelope, self.headers, self.new_gateway())[0], 409)
        with self.assertRaises(WorkflowConflict):
            self.dispatch()
        self.provider.restart.assert_called_once()
        self.assertEqual(self.posts, 1)

    def test_remote_stop_after_inspect_blocks_mutation(self):
        stopper = get_user_model().objects.create_user('e2e-stopper', is_staff=True)
        stopper.user_permissions.add(Permission.objects.get(codename='stop_remediation'))
        def inspect(_):
            stop.change(stopper, 'stop', '', 'Simulated emergency')
            return payload()
        self.provider.inspect.side_effect = inspect
        receipt = self.dispatch()
        self.assertEqual(receipt.status, 'unknown')
        self.assertEqual(self.ledger(), [('rejected',)])
        self.assertEqual(self.remote_reads, 2)
        self.provider.restart.assert_not_called()
        self.assertTrue(live._fenced(self.target))

    def test_control_partition_before_gateway_claim(self):
        self.partition = True
        receipt = self.dispatch()
        self.assertEqual(receipt.status, 'unknown')
        self.assertEqual(self.ledger(), [])
        self.provider.inspect.assert_not_called()
        self.provider.restart.assert_not_called()
        self.assertEqual(escalation.sweep(), 1)
        self.assertTrue(live._fenced(self.target))
