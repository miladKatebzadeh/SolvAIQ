import json
from datetime import timedelta
from unittest.mock import patch, MagicMock
from unittest import skipUnless
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import connection, connections, close_old_connections
from django.test import TestCase, TransactionTestCase, SimpleTestCase, override_settings, Client
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.incidents.models import Incident
from .models import RemediationPreflight, RemediationRehearsal
from . import remediation_provider as provider, remediation_preflight as preflight
from .remediation_rehearsal import simulate
from .workflow import WorkflowConflict
from .test_remediation_rehearsal import Fixture, CONFIG, INVENTORY

CONFIG={**CONFIG,'OPSHUB_REMEDIATION_PREFLIGHT_ENABLED':True,
    'OPSHUB_REMEDIATION_PREFLIGHT_URL':'https://inspection.example.test',
    'OPSHUB_REMEDIATION_PREFLIGHT_TOKEN':'test-token','OPSHUB_REMEDIATION_PREFLIGHT_CA_FILE':''}
TARGET={'container_id':'a'*64,'resource':'api','environment':'staging'}


def payload():
    return {'Id':'a'*64,'Name':'/api','RestartCount':2,
        'Config':{'Labels':{'com.opshub.environment':'staging','com.opshub.remediation':'enabled'},
                  'Env':['PRIVATE=secret']},
        'State':{'Status':'running','Running':True,'Paused':False,'Restarting':False,
                 'OOMKilled':False,'StartedAt':'2026-01-01T00:00:00.123456789Z',
                 'Health':{'Status':'unhealthy','Log':['PRIVATE']}}}


@override_settings(**CONFIG)
class ProviderTests(SimpleTestCase):
    def test_exact_identity_and_projection(self):
        with patch.object(provider,'_get',return_value=payload()) as get:
            ep=provider.endpoint()
            result=provider.inspect(ep,TARGET)
            get.assert_called_once_with(ep,'a'*64)
        self.assertEqual(result['restart_count'],2)
        self.assertEqual(result['health'],'unhealthy')
        self.assertTrue(result['identity_matched'])
        self.assertFalse(result['execution_authorized'])
        self.assertNotIn('PRIVATE',json.dumps(result))

    def test_reject_inconsistent_or_unbound_provider_data(self):
        for key,value in [('Id','b'*64),('Name','/API'),('RestartCount',True),
            ('Config',{'Labels':{'com.opshub.environment':'production','com.opshub.remediation':'enabled'}}),
            ('Config',{'Labels':{'com.opshub.environment':'staging'}}),
            ('State',{'Status':'running','Running':False,'Paused':False,'Restarting':False}),
            ('State',{'Status':'restarting','Running':True,'Paused':False,'Restarting':True})]:
            with self.subTest(key=key),patch.object(provider,'_get',return_value=payload()|{key:value}):
                with self.assertRaises(provider.ProviderError):
                    provider.inspect(provider.endpoint(),TARGET)

    def test_oom_or_missing_oom_state_is_rejected(self):
        for value in (True, None, 0):
            raw = payload()
            raw['State']['OOMKilled'] = value
            with patch.object(provider, '_get', return_value=raw), self.assertRaises(provider.ProviderError):
                provider.inspect(provider.endpoint(), TARGET)
        raw = payload()
        del raw['State']['OOMKilled']
        with patch.object(provider, '_get', return_value=raw), self.assertRaises(provider.ProviderError):
            provider.inspect(provider.endpoint(), TARGET)

    def test_transport_restricted_and_bounded(self):
        with patch.object(provider.requests,'Session') as session:
            client=session.return_value.__enter__.return_value
            response=client.get.return_value.__enter__.return_value
            response.status_code=200
            response.headers={}
            response.iter_content.return_value=[json.dumps(payload()).encode()]
            result=provider.inspect(provider.endpoint(),TARGET)
            self.assertEqual(result['status'],'running')
            self.assertFalse(client.trust_env)
            args,kwargs=client.get.call_args
            self.assertEqual(args,('https://inspection.example.test/containers/'+'a'*64+'/json',))
            self.assertFalse(kwargs['allow_redirects'])
            self.assertTrue(kwargs['verify'])
            self.assertEqual(kwargs['timeout'],(3,3))
            self.assertTrue(kwargs['stream'])
            self.assertEqual(kwargs['headers']['Authorization'],'Bearer test-token')
            for status,headers,chunks in [(302,{},[]),(200,{'Content-Encoding':'gzip'},[]),
                (200,{'Content-Length':str(provider.MAX_BYTES+1)},[]),
                (200,{},[b'x'*(provider.MAX_BYTES+1)]),
                (200,{},[b'{"Id":"a","Id":"b"}'])]:
                response.status_code=status
                response.headers=headers
                response.iter_content.return_value=chunks
                with self.assertRaises(provider.ProviderError):
                    provider.inspect(provider.endpoint(),TARGET)

    def test_configuration_rejects_untrusted_origins(self):
        for url in ('http://localhost','https://user:pass@example.test','https://example.test/path',
                    'https://example.test?next=other','https://example.test#fragment'):
            with self.settings(OPSHUB_REMEDIATION_PREFLIGHT_URL=url),self.assertRaises(provider.ProviderError):
                provider.endpoint()


class PreflightFixture(Fixture):
    def setUp(self):
        super().setUp()
        self.owner.user_permissions.add(Permission.objects.get(codename='run_remediationpreflight'))

    def complete_rehearsal(self):
        self.receipt=self.make_grant()
        simulate(self.owner,self.plan.pk,self.receipt.revision)
        return preflight.panel(self.plan,self.owner)['revision']


@override_settings(**CONFIG)
class PreflightTests(PreflightFixture,TestCase):
    def test_explicit_once_and_no_plan_or_incident_mutation(self):
        self.assertIsNone(preflight.panel(self.plan,self.owner))
        with self.assertRaises(WorkflowConflict):
            preflight.run(self.owner,self.plan.pk,'a'*64)
        revision=self.complete_rehearsal()
        before=list(self.plan.events.values())
        with patch.object(provider,'_get',return_value=payload()) as get,patch(
                'apps.mcp.runtime.MCPSandboxExecutor.execute_tool_safe') as legacy:
            with self.assertRaises(PermissionDenied):
                preflight.run(self.reviewer,self.plan.pk,revision)
            with self.assertRaises(WorkflowConflict):
                preflight.run(self.owner,self.plan.pk,'b'*64)
            result=preflight.run(self.owner,self.plan.pk,revision)
            with self.assertRaises(WorkflowConflict):
                preflight.run(self.owner,self.plan.pk,revision)
            get.assert_called_once()
            legacy.assert_not_called()
        self.assertEqual(result.status,'matched')
        self.assertFalse(result.observation['execution_authorized'])
        self.assertLessEqual(result.expires_at,result.started_at+timedelta(seconds=60))
        self.assertEqual(preflight.panel(self.plan,self.reviewer)['status'],'matched')
        with patch('apps.dashboard.remediation_preflight.timezone.now',return_value=result.expires_at):
            self.assertEqual(preflight.panel(self.plan,self.owner)['status'],'stale')
        self.plan.refresh_from_db()
        self.incident.refresh_from_db()
        self.assertEqual(self.plan.state,'approved')
        self.assertEqual(self.incident.status,'open')
        self.assertEqual(before,list(self.plan.events.values()))
        self.assertEqual(AuditEvent.objects.filter(resource_type='remediation_preflight').count(),2)

    def test_revalidation_after_read_and_fail_closed_no_retry(self):
        revision=self.complete_rehearsal()
        def changed(*args):
            Incident.objects.filter(pk=self.incident.pk).update(occurrence_count=2)
            return payload()
        with patch.object(provider,'_get',side_effect=changed) as get:
            result=preflight.run(self.owner,self.plan.pk,revision)
            self.assertEqual(result.status,'invalidated')
            self.assertEqual(result.observation,{})
            Incident.objects.filter(pk=self.incident.pk).update(occurrence_count=1)
            with self.assertRaises(WorkflowConflict):
                preflight.run(self.owner,self.plan.pk,revision)
            get.assert_called_once()

    def test_failure_and_configuration_change(self):
        revision=self.complete_rehearsal()
        with self.settings(OPSHUB_REMEDIATION_PREFLIGHT_URL='https://other.example.test'),patch.object(provider,'_get') as get:
            with self.assertRaises(WorkflowConflict):
                preflight.run(self.owner,self.plan.pk,revision)
            get.assert_not_called()
        with patch.object(provider,'_get',side_effect=provider.ProviderError('PRIVATE')):
            result=preflight.run(self.owner,self.plan.pk,revision)
        self.assertEqual(result.status,'unavailable')
        self.assertEqual(result.observation,{})
        with self.assertRaises(WorkflowConflict):
            preflight.run(self.owner,self.plan.pk,revision)

    def test_disabled_revoked_and_tampered_receipt(self):
        revision=self.complete_rehearsal()
        with self.settings(OPSHUB_REMEDIATION_PREFLIGHT_ENABLED=False),self.assertRaises(PermissionDenied):
            preflight.run(self.owner,self.plan.pk,revision)
        perm=Permission.objects.get(codename='run_remediationpreflight')
        self.owner.user_permissions.remove(perm)
        with self.assertRaises(PermissionDenied):
            preflight.run(self.owner,self.plan.pk,revision)
        self.owner.user_permissions.add(perm)
        RemediationRehearsal.objects.filter(pk=self.receipt.pk).update(result={'status':'simulated'})
        with self.assertRaises(WorkflowConflict):
            preflight.run(self.owner,self.plan.pk,revision)
        self.assertFalse(RemediationPreflight.objects.exists())

    def test_interrupted_claim_not_replayed(self):
        revision=self.complete_rehearsal()
        with patch.object(provider,'_get',side_effect=RuntimeError('interrupted')):
            with self.assertRaises(RuntimeError):
                preflight.run(self.owner,self.plan.pk,revision)
        self.assertEqual(RemediationPreflight.objects.get().status,'started')
        with self.assertRaises(WorkflowConflict):
            preflight.run(self.owner,self.plan.pk,revision)

    def test_http_csrf_and_no_get_io(self):
        revision=self.complete_rehearsal()
        detail=reverse('dashboard:plan_detail',args=[self.plan.pk])
        url=reverse('dashboard:plan_preflight',args=[self.plan.pk])
        browser=Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        with patch.object(provider,'_get',return_value=payload()) as get:
            self.assertContains(browser.get(detail),'Inspect exact target')
            self.assertEqual(browser.get(url).status_code,405)
            self.assertEqual(browser.post(url,{'revision':revision,'confirm':'yes'}).status_code,403)
            get.assert_not_called()
            data={'revision':revision,'confirm':'yes','csrfmiddlewaretoken':browser.cookies['csrftoken'].value}
            self.assertEqual(browser.post(url,{**data,'confirm':'no'}).status_code,400)
            self.assertEqual(browser.post(url,data).status_code,302)
            self.assertContains(browser.get(detail),'identity_matched')
            get.assert_called_once()


@skipUnless(connection.vendor=='postgresql','PostgreSQL row locks required')
@override_settings(**CONFIG)
class PreflightConcurrencyTests(PreflightFixture,TransactionTestCase):
    def test_concurrent_attempts_make_one_read(self):
        revision=self.complete_rehearsal()
        gate=Barrier(2)
        lock=Lock()
        calls=[]
        def read(*args):
            with lock:
                calls.append(1)
            return payload()
        def attempt(_):
            close_old_connections()
            try:
                actor=get_user_model().objects.get(pk=self.owner.pk)
                gate.wait(timeout=10)
                try:
                    return preflight.run(actor,self.plan.pk,revision).status
                except WorkflowConflict:
                    return 'rejected'
            finally:
                connections.close_all()
        with patch.object(provider,'_get',side_effect=read),ThreadPoolExecutor(max_workers=2) as pool:
            outcomes=list(pool.map(attempt,range(2)))
        self.assertCountEqual(outcomes,['matched','rejected'])
        self.assertEqual(calls,[1])
        self.assertEqual(RemediationPreflight.objects.count(),1)
