import io
import json
import os
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.collector.models import DockerBaseline, DockerMetric, SourceHeartbeat
from apps.incidents.models import Incident, IncidentEvent
from apps.incidents.signals import preview, MAX_EVENTS, MAX_BASELINES


@override_settings(OPSHUB_STATISTICAL_ANOMALY_ENABLED=True,
    OPSHUB_ISOLATION_FOREST_ENABLED=True, OPSHUB_FORECAST_ENABLED=True,
    OPSHUB_PREDICTIVE_ALERTS_ENABLED=True, OPSHUB_DRIFT_ENABLED=True,
    OPSHUB_PREDICTIVE_LIMITS={'api':{'cpu_percent':100}},
    OPSHUB_PREDICTIVE_SECONDS=60)
class SignalTests(TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':''})
        env.start()
        self.addCleanup(env.stop)
        self.now=timezone.now()
        self.at=self.now-timedelta(seconds=10)
        self.incident=Incident.objects.create(source='docker',resource='api',
            fingerprint='test-signal',title='PRIVATE title',description='PRIVATE description',
            first_seen=self.at,last_seen=self.at,status='resolved')
        self.event=IncidentEvent.objects.create(incident=self.incident,event_type='created',
            message='PRIVATE message',payload={'secret':'PRIVATE payload'})
        IncidentEvent.objects.filter(pk=self.event.pk).update(created_at=self.at)
        self.baseline=DockerBaseline.objects.create(container_name='api',identity='PRIVATE-ID:0',
            observed_at=self.at,history=[{'secret':'PRIVATE history'}],
            result={'status':'anomaly','metrics':{'cpu_percent':{'value':95,'spike':True,
                'shift':True,'z_score':4,'ewma_score':-5}},
                'isolation_forest':{'status':'anomaly','score':.8,'threshold':.6},
                'drift':{'status':'ready','threshold':.6,'metrics':{'cpu_percent':
                    {'ks':.8,'flagged':True,'mean_change':20}}},
                'predictive_alerts':{'cpu_percent':{'status':'active','limit':100,
                    'latest':95,'predicted':110,'horizon_seconds':60,
                    'since':(self.at-timedelta(seconds=10)).timestamp(),
                    'crossing_at':(self.at+timedelta(seconds=50)).timestamp(),
                    'expires_at':(self.at+timedelta(seconds=40)).timestamp()}},
                'extra':'PRIVATE result'})
        self.metric=DockerMetric.objects.create(container_name='api',status='running',
            timestamp=self.at,restart_count=0,container_logs='PRIVATE logs')
        SourceHeartbeat.objects.create(source='docker',last_success=self.at)

    def report(self,**kwargs):
        return preview(now=self.now,**kwargs)

    def test_contract_stable_ids_and_no_writes_or_raw_text(self):
        before=list(DockerBaseline.objects.values())
        events=list(IncidentEvent.objects.values())
        report=self.report()
        signals=report['signals']
        self.assertEqual({s['kind'] for s in signals},
            {'incident_event','z_score','ewma','isolation_forest','input_drift','predictive_threshold'})
        self.assertEqual(len({s['signal_id'] for s in signals}),6)
        self.assertTrue(all(s['schema_version']==1 and not s['execution_authorized'] for s in signals))
        self.assertEqual([s['signal_id'] for s in signals],
            [s['signal_id'] for s in preview(now=self.now+timedelta(seconds=1))['signals']])
        self.assertNotIn('PRIVATE',json.dumps(report,allow_nan=False))
        event=next(s for s in signals if s['kind']=='incident_event')
        self.assertEqual(event['provenance'],{'incident_id':self.incident.pk,'event_id':self.event.pk})
        self.assertIsNone(event['expires_at'])
        self.assertEqual(event['category'],'observed_event')
        forecast=next(s for s in signals if s['kind']=='predictive_threshold')
        self.assertEqual(forecast['category'],'prediction')
        self.assertEqual(forecast['unit'],'percent')
        self.assertEqual(list(DockerBaseline.objects.values()),before)
        self.assertEqual(list(IncidentEvent.objects.values()),events)
        self.assertEqual(Incident.objects.get(pk=self.incident.pk).status,'resolved')

    def test_freshness_scope_and_ambiguous_metric(self):
        self.assertEqual(self.report(source='jenkins')['signals'],[])
        self.assertEqual(self.report(resource='other')['signals'],[])
        DockerMetric.objects.create(container_name='api',timestamp=self.at,status='running')
        self.assertEqual([s['kind'] for s in self.report()['signals']],['incident_event'])
        DockerMetric.objects.exclude(pk=self.metric.pk).delete()
        DockerMetric.objects.filter(pk=self.metric.pk).update(restart_count=1)
        self.assertEqual(len(self.report()['signals']),1)
        DockerMetric.objects.filter(pk=self.metric.pk).update(restart_count=0)
        SourceHeartbeat.objects.filter(source='docker').update(last_success=self.now)
        self.assertEqual(len(self.report()['signals']),1)
        SourceHeartbeat.objects.filter(source='docker').update(last_success=self.at)
        self.assertEqual(len(preview(now=self.at+timedelta(minutes=5))['signals']),1)

    def test_disabled_channels_expired_prediction_and_bad_values(self):
        with self.settings(OPSHUB_STATISTICAL_ANOMALY_ENABLED=False):
            self.assertEqual(len(self.report()['signals']),1)
        with self.settings(OPSHUB_ISOLATION_FOREST_ENABLED=False,OPSHUB_DRIFT_ENABLED=False,
                OPSHUB_PREDICTIVE_LIMITS={'api':{'cpu_percent':200}}):
            self.assertEqual({s['kind'] for s in self.report()['signals']},
                {'incident_event','z_score','ewma'})
        self.assertNotIn('predictive_threshold',{s['kind'] for s in preview(
            now=self.at+timedelta(seconds=41))['signals']})
        data=self.baseline.result
        data['metrics']['cpu_percent']['value']=True
        data['isolation_forest']['score']='0.99'
        data['drift']['metrics']['cpu_percent']['ks']=2
        data['predictive_alerts']['cpu_percent']['status']='pending'
        self.baseline.save(update_fields=['result'])
        self.assertEqual(len(self.report()['signals']),1)

    def test_event_window_cap_and_noneligible_events(self):
        IncidentEvent.objects.create(incident=self.incident,event_type='resolved')
        IncidentEvent.objects.bulk_create([IncidentEvent(incident=self.incident,event_type='occurrence')
            for _ in range(MAX_EVENTS+1)])
        result=preview(now=timezone.now())
        self.assertTrue(result['coverage']['incident_events_truncated'])
        self.assertEqual(sum(s['kind']=='incident_event' for s in result['signals']),MAX_EVENTS)
        self.assertTrue(all(s['values'].get('event_type')!='resolved' for s in result['signals']))

    def test_command_scope_and_hosted_denial(self):
        output=io.StringIO()
        call_command('preview_signals',source='docker',resource='api',stdout=output)
        self.assertEqual(json.loads(output.getvalue())['schema_version'],1)
        with self.assertRaises(CommandError):
            call_command('preview_signals',hours=0,stdout=io.StringIO())
        with patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':'hosted'}):
            with self.assertRaises(CommandError):
                call_command('preview_signals',stdout=io.StringIO())

    def test_baseline_cap_and_incomplete_duplicate_check(self):
        DockerBaseline.objects.bulk_create([DockerBaseline(container_name=f'x{i:02d}',
            identity='id:0',observed_at=self.at,result={}) for i in range(MAX_BASELINES)])
        self.assertTrue(self.report()['coverage']['baseline_rows_truncated'])
        DockerMetric.objects.bulk_create([DockerMetric(container_name='api',timestamp=self.at,
            status='running') for _ in range(MAX_BASELINES*2+1)])
        result=self.report()
        self.assertTrue(result['coverage']['fleet_metric_rows_truncated'])
        self.assertEqual(len(result['signals']),1)
