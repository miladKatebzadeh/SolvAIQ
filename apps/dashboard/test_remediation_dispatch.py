import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Lock
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import connection, connections, close_old_connections, IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings, Client
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.incidents.models import Incident
from .models import RemediationDispatch, RemediationPlan, RemediationPreflight, RemediationStop
from . import remediation_dispatch as live, remediation_gateway as gateway
from . import remediation_preflight as preflight, remediation_provider as provider
from .test_remediation_preflight import PreflightFixture, CONFIG, payload
from .workflow import WorkflowConflict, transition, actions_for

CONFIG={**CONFIG,'OPSHUB_REMEDIATION_EXECUTION_ENABLED':True,
    'OPSHUB_RECOVERY_VERIFICATION_ENABLED':True,
    'OPSHUB_REMEDIATION_GATEWAY_URL':'https://restart.example.test',
    'OPSHUB_REMEDIATION_GATEWAY_TOKEN':'different-test-token',
    'OPSHUB_REMEDIATION_GATEWAY_CA_FILE':'',
    'OPSHUB_REMEDIATION_STOP_READ_TOKEN':'test-only-stop-token-not-for-deployment'}


@override_settings(**CONFIG)
class GatewayTests(SimpleTestCase):
    def test_fixed_transport_and_matching_ack_only(self):
        ep=gateway.endpoint()
        envelope={'version':1,'request_id':'00000000-0000-4000-8000-000000000001'}
        with patch.object(gateway.requests,'Session') as session:
            client=session.return_value.__enter__.return_value
            response=client.post.return_value.__enter__.return_value
            response.status_code=202
            response.headers={}
            response.iter_content.return_value=[json.dumps({'request_id':envelope['request_id'],
                'status':'accepted'}).encode()]
            self.assertEqual(gateway.submit(ep,envelope),'acknowledged')
            self.assertFalse(client.trust_env)
            args,kwargs=client.post.call_args
            self.assertEqual(args,('https://restart.example.test/v1/restart',))
            self.assertEqual(kwargs['json'],envelope)
            self.assertEqual(kwargs['headers']['Idempotency-Key'],envelope['request_id'])
            self.assertEqual(kwargs['headers']['Authorization'],'Bearer different-test-token')
            self.assertTrue(kwargs['verify'])
            self.assertFalse(kwargs['allow_redirects'])
            self.assertEqual(kwargs['timeout'],(3,3))
            for status,headers,body in [(200,{},b'{}'),(302,{},b'{}'),
                    (202,{},b'{"request_id":"wrong","status":"accepted"}'),
                    (202,{},b'{"request_id":"wrong","request_id":"wrong"}'),
                    (202,{'Content-Encoding':'gzip'},b'{}'),
                    (202,{},b'x'*(gateway.MAX_RESPONSE+1))]:
                response.status_code=status
                response.headers=headers
                response.iter_content.return_value=[body]
                self.assertEqual(gateway.submit(ep,envelope),'unknown')
            client.post.side_effect=gateway.requests.Timeout
            self.assertEqual(gateway.submit(ep,envelope),'unknown')

    def test_gateway_origin_and_flag(self):
        for url in ('http://localhost','https://user:pass@example.test',
                'https://example.test/path','https://example.test?x=y'):
            with self.settings(OPSHUB_REMEDIATION_GATEWAY_URL=url),self.assertRaises(provider.ProviderError):
                gateway.endpoint()


class LiveFixture(PreflightFixture):
    def setUp(self):
        super().setUp()
        RemediationStop.objects.update_or_create(pk=1, defaults={'stopped': False})
        self.owner.user_permissions.add(Permission.objects.get(codename='run_remediationdispatch'))
        self.reviewer.user_permissions.add(Permission.objects.get(codename='review_remediationdispatch'))

    def observe(self, raw=None):
        revision=self.complete_rehearsal()
        with patch.object(provider,'_get',return_value=payload() if raw is None else raw):
            self.check=preflight.run(self.owner,self.plan.pk,revision)
        self.assertEqual(self.check.status,'matched')

    def approve_live(self):
        view=live.panel(self.plan,self.reviewer)
        self.assertTrue(view['can_grant'])
        return live.grant(self.reviewer,self.plan.pk,view['revision'])


@override_settings(**CONFIG)
class DispatchGateTests(LiveFixture,TestCase):
    def test_disabled_feature_and_sqlite_no_dispatch(self):
        with self.settings(OPSHUB_REMEDIATION_EXECUTION_ENABLED=False):
            self.assertFalse(live.available())
            with self.assertRaises(PermissionDenied):
                live.grant(self.reviewer,self.plan.pk,'a'*64)
        if connection.vendor!='postgresql':
            self.assertFalse(live.available())
            with self.assertRaises(PermissionDenied):
                live.dispatch(self.owner,self.plan.pk,'a'*64)


@skipUnless(connection.vendor=='postgresql','Live claims require PostgreSQL')
@override_settings(**CONFIG)
class DispatchTests(LiveFixture,TestCase):
    def test_separate_live_grant_and_single_ack(self):
        self.observe()
        view=live.panel(self.plan,self.reviewer)
        with patch.object(gateway,'submit',return_value='acknowledged') as submit:
            with self.assertRaises(PermissionDenied):
                live.grant(self.owner,self.plan.pk,view['revision'])
            with self.assertRaises(WorkflowConflict):
                live.dispatch(self.owner,self.plan.pk,view['revision'])
            row=self.approve_live()
            self.assertLessEqual(row.expires_at,self.check.expires_at)
            self.assertLessEqual(row.expires_at,timezone.now()+timedelta(seconds=30))
            with self.assertRaises(PermissionDenied):
                live.dispatch(self.reviewer,self.plan.pk,row.revision)
            with self.assertRaises(WorkflowConflict):
                live.dispatch(self.owner,self.plan.pk,'b'*64)
            receipt=live.dispatch(self.owner,self.plan.pk,row.revision)
            self.assertEqual(receipt.status,'acknowledged')
            with self.assertRaises(WorkflowConflict):
                live.dispatch(self.owner,self.plan.pk,row.revision)
            submit.assert_called_once()
            ep,envelope=submit.call_args.args
            self.assertEqual(envelope['request_id'],str(row.request_id))
            self.assertEqual(envelope['target']['container_id'],'a'*64)
            self.assertEqual(envelope['expected_observation']['started_at'],'2026-01-01T00:00:00.123456789Z')
        self.plan.refresh_from_db()
        self.incident.refresh_from_db()
        self.assertEqual(self.plan.state,'verify')
        self.assertEqual(self.incident.status,'open')
        self.assertEqual(AuditEvent.objects.filter(resource_type='remediation_dispatch').count(),3)
        self.assertNotIn('report',dict(actions_for(self.plan,self.owner)))
        self.assertEqual(self.plan.recovery.status,'pending')
        self.assertEqual(self.plan.recovery.report.actor,'system')
        with self.settings(OPSHUB_RECOVERY_VERIFICATION_ENABLED=False):
            self.assertNotIn('report',dict(actions_for(self.plan,self.owner)))

    def test_unknown_outcome_blocks_reporting_even_when_disabled(self):
        self.observe()
        row=self.approve_live()
        with patch.object(gateway,'submit',return_value='unknown') as submit:
            receipt=live.dispatch(self.owner,self.plan.pk,row.revision)
            self.assertEqual(receipt.status,'unknown')
            self.plan.refresh_from_db()
            with self.settings(OPSHUB_REMEDIATION_EXECUTION_ENABLED=False):
                self.assertEqual(live.panel(self.plan,self.owner)['status'],'unknown')
                self.assertNotIn('report',dict(actions_for(self.plan,self.owner)))
                with self.assertRaises(WorkflowConflict):
                    transition(self.owner,self.plan.pk,action='report',expected_state='manual',
                        expected_digest=self.plan.digest,note='Cannot assume completion')
            submit.assert_called_once()
        self.assertTrue(live._fenced({'resource':'api','container_id':'b'*64}))
        self.assertTrue(live._fenced({'resource':'other','container_id':'a'*64}))

    def test_crash_preserves_claim_and_no_retry(self):
        self.observe()
        row=self.approve_live()
        with patch.object(gateway,'submit',side_effect=RuntimeError('interrupted')) as submit:
            with self.assertRaises(RuntimeError):
                live.dispatch(self.owner,self.plan.pk,row.revision)
            with self.assertRaises(WorkflowConflict):
                live.dispatch(self.owner,self.plan.pk,row.revision)
            submit.assert_called_once()
        row.refresh_from_db()
        self.assertEqual(row.status,'claimed')
        self.assertIsNotNone(row.claimed_at)
        self.assertIsNone(row.finished_at)

    def test_revoked_expired_or_changed_scope_no_send(self):
        self.observe()
        row=self.approve_live()
        perm=Permission.objects.get(codename='review_remediationdispatch')
        with patch.object(gateway,'submit') as submit:
            self.reviewer.user_permissions.remove(perm)
            with self.assertRaises(PermissionDenied):
                live.dispatch(self.owner,self.plan.pk,row.revision)
            self.reviewer.user_permissions.add(perm)
            with self.settings(OPSHUB_REMEDIATION_GATEWAY_URL='https://other.example.test'):
                with self.assertRaises(WorkflowConflict):
                    live.dispatch(self.owner,self.plan.pk,row.revision)
            Incident.objects.filter(pk=self.incident.pk).update(occurrence_count=2)
            with self.assertRaises(WorkflowConflict):
                live.dispatch(self.owner,self.plan.pk,row.revision)
            Incident.objects.filter(pk=self.incident.pk).update(occurrence_count=1)
            with patch('apps.dashboard.remediation_dispatch.timezone.now',return_value=row.expires_at):
                with self.assertRaises(WorkflowConflict):
                    live.dispatch(self.owner,self.plan.pk,row.revision)
            submit.assert_not_called()
        row.refresh_from_db()
        self.assertIsNone(row.claimed_at)

    def test_healthy_and_missing_lifetime_denied(self):
        raw=payload()
        raw['State']['Health']['Status']='healthy'
        self.observe(raw)
        with patch.object(gateway,'submit') as submit:
            self.assertIsNone(live.panel(self.plan,self.reviewer))
            with self.assertRaises(WorkflowConflict):
                live.grant(self.reviewer,self.plan.pk,'a'*64)
            submit.assert_not_called()

    def test_http_confirmation_csrf_and_no_get_submission(self):
        self.observe()
        detail=reverse('dashboard:plan_detail',args=[self.plan.pk])
        url=reverse('dashboard:plan_dispatch',args=[self.plan.pk])
        browser=Client(enforce_csrf_checks=True)
        browser.force_login(self.reviewer)
        with patch.object(gateway,'submit',return_value='acknowledged') as submit:
            self.assertContains(browser.get(detail),'Grant one live restart')
            revision=live.panel(self.plan,self.reviewer)['revision']
            data={'action':'grant','revision':revision,'confirm':'restart'}
            self.assertEqual(browser.get(url).status_code,405)
            self.assertEqual(browser.post(url,data).status_code,403)
            data['csrfmiddlewaretoken']=browser.cookies['csrftoken'].value
            self.assertEqual(browser.post(url,{**data,'confirm':'yes'}).status_code,400)
            self.assertEqual(browser.post(url,data).status_code,302)
            submit.assert_not_called()
            self.client.force_login(self.owner)
            self.assertContains(self.client.get(detail),'Submit live restart request')
            row=RemediationDispatch.objects.get(plan=self.plan)
            self.assertEqual(self.client.post(url,{'action':'dispatch','confirm':'restart',
                'revision':row.revision}).status_code,302)
            submit.assert_called_once()


@skipUnless(connection.vendor=='postgresql','PostgreSQL row locks required')
@override_settings(**CONFIG)
class DispatchConcurrencyTests(LiveFixture,TransactionTestCase):
    def test_concurrent_owner_posts_only_one_submission(self):
        self.observe()
        row=self.approve_live()
        gate=Barrier(2)
        lock=Lock()
        calls=[]
        def send(*args):
            with lock:
                calls.append(1)
            return 'acknowledged'
        def attempt(_):
            close_old_connections()
            try:
                actor=get_user_model().objects.get(pk=self.owner.pk)
                gate.wait(timeout=10)
                try:
                    return live.dispatch(actor,self.plan.pk,row.revision).status
                except WorkflowConflict:
                    return 'rejected'
            finally:
                connections.close_all()
        with patch.object(gateway,'submit',side_effect=send),ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(attempt,range(2)))
        self.assertCountEqual(outcomes,['acknowledged','rejected'])
        self.assertEqual(calls,[1])
        self.assertEqual(RemediationDispatch.objects.filter(claimed_at__isnull=False).count(),1)
