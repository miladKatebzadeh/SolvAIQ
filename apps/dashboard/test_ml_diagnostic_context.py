import json
import os
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.collector.models import DockerBaseline, DockerMetric, SourceHeartbeat
from apps.incidents.ml_signal_review import capture, review
from apps.incidents.models import Incident, IncidentEvent, MLSignalRecord
from .diagnostic_jobs import diagnose_job
from .ml_diagnostic_context import retrieve
from .models import DiagnosticJob


@override_settings(OPSHUB_DJANGO_UI_ENABLED=True, OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True,
    OPSHUB_ML_INCIDENT_ENABLED=True, OPSHUB_ML_DIAGNOSTICS_ENABLED=True,
    OPSHUB_STATISTICAL_ANOMALY_ENABLED=True, OPSHUB_ISOLATION_FOREST_ENABLED=True,
    OPSHUB_FORECAST_ENABLED=True, OPSHUB_PREDICTIVE_ALERTS_ENABLED=True,
    OPSHUB_PREDICTIVE_LIMITS={'api':{'cpu_percent':100}}, OPSHUB_PREDICTIVE_SECONDS=60,
    OPSHUB_DRIFT_ENABLED=True, OPSHUB_RAG_GRAPH_ENABLED=False,
    OPSHUB_RAG_INCIDENT_MEMORY_ENABLED=False, OPSHUB_DIAGNOSTIC_MCP_ENABLED=False)
class MLDiagnosticContextTests(TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':''})
        env.start()
        self.addCleanup(env.stop)
        self.owner=get_user_model().objects.create_user('ml-owner',is_staff=True)
        self.owner.user_permissions.add(*Permission.objects.filter(codename__in=[
            'add_diagnosticjob','add_remediationplan','change_incident','view_incident','view_mlsignalrecord']))
        self.at=timezone.now()-timedelta(seconds=10)
        self.incident=self.make_incident('api')
        self.anchor=self.event(self.incident,self.at+timedelta(seconds=1))
        self.prior=self.event(self.incident,self.at-timedelta(seconds=1))
        at=self.at.timestamp()
        DockerBaseline.objects.create(container_name='api',identity='PRIVATE-id:0',
            observed_at=self.at,result={'status':'anomaly','metrics':{'cpu_percent':{
                'value':95,'spike':True,'shift':True,'z_score':4,'ewma_score':5}},
                'isolation_forest':{'status':'anomaly','score':.8,'threshold':.6},
                'drift':{'status':'ready','threshold':.6,'metrics':{'cpu_percent':
                    {'ks':.8,'flagged':True,'mean_change':20}}},
                'predictive_alerts':{'cpu_percent':{'status':'active','limit':100,
                    'latest':95,'predicted':110,'horizon_seconds':60,'since':at-10,
                    'crossing_at':at+50,'expires_at':at+45}}})
        DockerMetric.objects.create(container_name='api',timestamp=self.at,
            status='running',restart_count=0,container_logs='PRIVATE log')
        SourceHeartbeat.objects.create(source='docker',last_success=self.at)
        self.assertEqual(capture()['captured'],5)
        self.now=timezone.now()+timedelta(seconds=1)

    def make_incident(self,resource):
        return Incident.objects.create(source='docker',resource=resource,
            fingerprint=f'ml-context-{Incident.objects.count()}',
            title='PRIVATE title',description='PRIVATE description',
            first_seen=self.at-timedelta(minutes=1),last_seen=self.at)

    def event(self,incident,at):
        event=IncidentEvent.objects.create(incident=incident,event_type='created',
            payload={'private':'PRIVATE'})
        IncidentEvent.objects.filter(pk=event.pk).update(created_at=at)
        return event

    def job(self,incident=None,*,status='complete'):
        return DiagnosticJob.objects.create(owner=self.owner,incident=incident or self.incident,
            question='Investigate memory',status=status,
            finished_at=timezone.now() if status=='complete' else None)

    def test_current_values_policy_and_historical_groups(self):
        job=self.job()
        before=list(MLSignalRecord.objects.values())
        packet=retrieve(job,self.owner,self.now)
        self.assertEqual(packet['status'],'available')
        self.assertEqual(len(packet['current_ml']),5)
        self.assertEqual({s['kind'] for s in packet['current_ml']},
            {'z_score','ewma','isolation_forest','predictive_threshold','input_drift'})
        self.assertEqual(len({s['observation_group'] for s in packet['current_ml']}),1)
        self.assertEqual(next(s for s in packet['current_ml'] if s['kind']=='z_score')['values']['score'],4)
        self.assertEqual(packet['priority']['components']['fresh_ml_detector'],6)
        self.assertNotIn('rank',packet['priority'])
        self.assertEqual(packet['correlation']['anchor_event_id'],self.anchor.pk)
        self.assertEqual(len(packet['correlation']['associations']),2)
        self.assertIn(self.prior.pk,[s.get('event_id') for s in packet['correlation']['associations']])
        self.assertNotIn('PRIVATE',json.dumps(packet))
        self.assertFalse(packet['execution_authorized'])
        self.assertEqual(before,list(MLSignalRecord.objects.values()))

    def test_exact_scope_stale_config_and_advisory(self):
        job=self.job()
        other=self.job(self.make_incident('API'))
        self.assertEqual(retrieve(other,self.owner,self.now)['current_ml'],[])
        with self.settings(OPSHUB_PREDICTIVE_LIMITS={'api':{'cpu_percent':200}}):
            self.assertNotIn('predictive_threshold',{x['kind'] for x in retrieve(job,self.owner,self.now)['current_ml']})
        result=review(MLSignalRecord.objects.get(kind='z_score').pk,'promote')
        advisory=self.job(Incident.objects.get(pk=result['incident_id']))
        packet=retrieve(advisory,self.owner,timezone.now()+timedelta(seconds=1))
        self.assertEqual(packet['lane'],'advisory')
        self.assertEqual([s['kind'] for s in packet['current_ml']],['z_score'])
        self.assertIsNone(packet['priority'])
        self.assertEqual(packet['correlation']['status'],'not_applicable')
        self.assertEqual(retrieve(job,self.owner,self.at+timedelta(minutes=6))['current_ml'],[])

    def test_permissions_hosted_and_occurrence_change(self):
        job=self.job()
        other=get_user_model().objects.create_user('other-ml',is_staff=True)
        other.user_permissions.set(self.owner.user_permissions.all())
        self.assertIsNone(retrieve(job,other,self.now))
        with self.settings(OPSHUB_ML_DIAGNOSTICS_ENABLED=False):
            self.assertIsNone(retrieve(job,self.owner,self.now))
        with patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':'hosted'}):
            self.assertIsNone(retrieve(job,self.owner,self.now))
        Incident.objects.filter(pk=self.incident.pk).update(occurrence_count=2)
        self.assertEqual(retrieve(job,self.owner,self.now)['status'],'scope_unavailable')
        self.owner.user_permissions.remove(Permission.objects.get(codename='view_mlsignalrecord'))
        for key in ('_perm_cache','_user_perm_cache','_group_perm_cache'):
            self.owner.__dict__.pop(key,None)
        self.assertIsNone(retrieve(job,self.owner,self.now))

    def test_graph_only_preceding_actual_event_and_budget(self):
        dep=self.make_incident('db')
        ev=self.event(dep,self.at-timedelta(seconds=5))
        self.event(dep,self.at+timedelta(seconds=2))
        graph=json.dumps({'version':1,'nodes':[
            {'id':key,'source':'docker','resource':key,'document_ids':[]} for key in ('api','db')],
            'edges':[{'from':'api','to':'db','relation':'depends_on'}]})
        with self.settings(OPSHUB_RAG_GRAPH_ENABLED=True,OPSHUB_RAG_GRAPH_JSON=graph):
            packet=retrieve(self.job(),self.owner,self.now)
        entries=[x for x in packet['correlation']['associations'] if x['relationship']=='declared_dependency']
        self.assertEqual([x['event_id'] for x in entries],[ev.pk])
        self.assertEqual(entries[0]['path'],['api','db'])
        self.assertEqual(packet['priority']['components']['recent_dependency_events'],2)
        with patch('apps.dashboard.ml_diagnostic_context.MAX_PACKET_CHARS',1):
            self.assertEqual(retrieve(self.job(),self.owner,self.now)['status'],'budget_exceeded')

    def test_diagnostic_job_persists_server_packet_and_ui(self):
        job=self.job(status='running')
        with patch('apps.dashboard.diagnostic_jobs.diagnose',return_value={
                'engine_status':'ok','reply':'{}','user_report':{'summary':'Result','ml_context':{'fake':True}}}) as diagnose:
            report=diagnose_job(job.pk)
        self.assertFalse(diagnose.call_args.kwargs['allow_remediation'])
        self.assertEqual(report['ml_context'],diagnose.call_args.kwargs['ml_context'])
        self.assertNotIn('fake',report['ml_context'])
        job.result=report
        job.status='complete'
        job.save(update_fields=['result','status'])
        self.client.force_login(self.owner)
        page=self.client.get(reverse('dashboard:diagnostic_detail',args=[job.pk]))
        self.assertContains(page,'ML and triage context')
        self.assertContains(page,'predictive_threshold')
        self.assertContains(page,'not confidence or queue rank')

    def test_scope_rechecked_before_model_call(self):
        job=self.job(status='running')
        def changed(*args):
            Incident.objects.filter(pk=self.incident.pk).update(occurrence_count=2)
            return {'status':'available'}
        with patch('apps.dashboard.ml_diagnostic_context.retrieve',side_effect=changed), patch(
                'apps.dashboard.diagnostic_jobs.diagnose') as diagnose:
            with self.assertRaises(PermissionError):
                diagnose_job(job.pk)
            diagnose.assert_not_called()
