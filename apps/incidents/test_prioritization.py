import io
import json
import os
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.collector.models import DockerBaseline, DockerMetric, SourceHeartbeat
from apps.incidents.ml_signal_review import capture, review
from apps.incidents.models import Incident, IncidentEvent, MLSignalRecord
from apps.incidents.prioritization import prioritize, MAX_INCIDENTS, MAX_ADVISORIES


@override_settings(OPSHUB_ML_INCIDENT_ENABLED=True, OPSHUB_DJANGO_UI_ENABLED=True,
    OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True, OPSHUB_STATISTICAL_ANOMALY_ENABLED=True,
    OPSHUB_ISOLATION_FOREST_ENABLED=True, OPSHUB_DRIFT_ENABLED=True,
    OPSHUB_FORECAST_ENABLED=True, OPSHUB_PREDICTIVE_ALERTS_ENABLED=True,
    OPSHUB_PREDICTIVE_LIMITS={'api':{'cpu_percent':100}}, OPSHUB_PREDICTIVE_SECONDS=60,
    OPSHUB_RAG_GRAPH_ENABLED=False)
class PriorityTests(TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':''})
        env.start()
        self.addCleanup(env.stop)
        self.at=timezone.now()-timedelta(seconds=5)
        self.now=timezone.now()+timedelta(seconds=1)

    def incident(self,resource='api',severity='medium',source='docker',**extra):
        defaults={'first_seen':self.at-timedelta(minutes=10),'last_seen':self.at}
        defaults.update(extra)
        return Incident.objects.create(source=source,resource=resource,
            severity=severity,fingerprint=f'priority-{Incident.objects.count()}',
            title='PRIVATE title',description='PRIVATE details',**defaults)

    def event(self,incident,seconds=0):
        event=IncidentEvent.objects.create(incident=incident,event_type='created',
            payload={'private':'PRIVATE'})
        IncidentEvent.objects.filter(pk=event.pk).update(created_at=self.at-timedelta(seconds=seconds))
        return event

    def collect(self):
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

    def report(self,**kwargs):
        return prioritize(now=self.now,**kwargs)

    def test_severity_dominates_and_ties_are_deterministic(self):
        critical=self.incident(severity='critical',last_seen=self.at-timedelta(minutes=7))
        high=self.incident(severity='high',occurrence_count=100)
        first=self.incident('one')
        second=self.incident('two')
        self.incident('closed','critical',status='resolved')
        before=list(Incident.objects.values())
        result=self.report()
        rows=result['incidents']
        self.assertEqual([r['incident_id'] for r in rows],[critical.pk,high.pk,first.pk,second.pk])
        self.assertEqual([r['score'] for r in rows],[76,63,32,32])
        self.assertEqual(rows[0]['ledger_freshness'],'older')
        self.assertEqual(rows[1]['components']['recurrence'],6)
        self.assertEqual([r['rank'] for r in rows],[1,2,3,4])
        self.assertFalse(result['execution_authorized'])
        self.assertNotIn('PRIVATE',json.dumps(result))
        self.assertEqual(list(Incident.objects.values()),before)

    def test_fresh_detector_bonus_once_and_current_snapshot_match(self):
        incident=self.incident()
        self.incident(source='jenkins')
        self.incident(resource='API')
        self.collect()
        rows={r['incident_id']:r for r in self.report()['incidents']}
        result=rows[incident.pk]
        self.assertEqual(result['components']['fresh_ml_detector'],6)
        self.assertEqual(result['ml_observation_count'],1)
        self.assertEqual(len(result['ml_context']),5)
        self.assertTrue(all(r['components']['fresh_ml_detector']==0 for pk,r in rows.items() if pk!=incident.pk))
        for record in MLSignalRecord.objects.filter(kind__in=('z_score','ewma','isolation_forest')):
            review(record.pk,'dismiss')
        result=self.report(resource='api',source='docker')['incidents'][0]
        self.assertEqual(result['components']['fresh_ml_detector'],0)
        self.assertEqual({r['kind'] for r in result['ml_context']},{'predictive_threshold','input_drift'})
        SourceHeartbeat.objects.filter(source='docker').update(last_success=self.now)
        self.assertEqual(self.report(resource='api')['incidents'][0]['ml_context'],[])

    def test_changed_configuration_and_stale_or_future_time(self):
        incident=self.incident()
        self.collect()
        with self.settings(OPSHUB_STATISTICAL_ANOMALY_ENABLED=False):
            self.assertEqual(self.report()['incidents'][0]['ml_context'],[])
        with self.settings(OPSHUB_PREDICTIVE_LIMITS={'api':{'cpu_percent':200}}):
            self.assertNotIn('predictive_threshold',{r['kind'] for r in self.report()['incidents'][0]['ml_context']})
        baseline=DockerBaseline.objects.get(pk='api')
        baseline.result['metrics']['cpu_percent']['z_score']=8
        baseline.save(update_fields=['result'])
        self.assertNotIn('z_score',{r['kind'] for r in self.report()['incidents'][0]['ml_context']})
        Incident.objects.filter(pk=incident.pk).update(last_seen=self.now+timedelta(seconds=1))
        row=self.report()['incidents'][0]
        self.assertEqual(row['ledger_freshness'],'invalid')
        self.assertEqual(row['components']['recent_ledger_update'],0)
        self.assertEqual(row['components']['fresh_ml_detector'],0)
        self.assertEqual(prioritize(now=self.at+timedelta(minutes=6))['incidents'][0]['ml_context'],[])

    def test_advisory_separate_even_when_metadata_removed(self):
        normal=self.incident('api','low')
        marked=self.incident('other','critical',metadata={'ml_advisory':True})
        self.collect()
        promoted=review(MLSignalRecord.objects.get(kind='z_score').pk,'promote')
        Incident.objects.filter(pk=promoted['incident_id']).update(metadata={},severity='critical')
        report=self.report()
        self.assertEqual([r['incident_id'] for r in report['incidents']],[normal.pk])
        self.assertEqual({r['incident_id'] for r in report['advisories']},{marked.pk,promoted['incident_id']})
        self.assertTrue(all(r['score'] is None and r['lane']=='advisory' for r in report['advisories']))

    def test_dependencies_only_recent_actual_events_distinct_and_bounded(self):
        root=self.incident('api','high')
        self.event(root)
        nodes=[{'id':key,'source':'docker','resource':key,'document_ids':[]}
            for key in ('api','db','cache','storage','old','consumer','far','advisory')]
        edges=[{'from':left,'to':right,'relation':'depends_on'} for left,right in
            [('api','db'),('api','cache'),('api','storage'),('api','old'),
             ('api','advisory'),('consumer','api'),('storage','db'),('db','far')]]
        # far is two hops and eligible if it has a recent event.
        for key in ('db','cache','storage','far','consumer'):
            self.event(self.incident(key),10)
        self.event(self.incident('db'),15)
        self.event(self.incident('old'),400)
        self.event(self.incident('advisory',metadata={'ml_advisory':True}),10)
        raw=json.dumps({'version':1,'nodes':nodes,'edges':edges})
        self.assertEqual(self.report(resource='api')['incidents'][0]['components']['recent_dependency_events'],0)
        with self.settings(OPSHUB_RAG_GRAPH_ENABLED=True,OPSHUB_RAG_GRAPH_JSON=raw):
            row=self.report(resource='api',include_dependencies=True)['incidents'][0]
            self.assertEqual(row['components']['recent_dependency_events'],6)
            self.assertEqual({x['path'][-1] for x in row['dependency_events']},{'db','cache','storage','far'})
            self.assertEqual(row['graph_status'],'mapped')
        with self.assertRaises(ValueError):
            self.report(include_dependencies=True)

    def test_bounds_scope_and_command_denial(self):
        for i in range(MAX_INCIDENTS+1):
            self.incident(f'ordinary{i}',severity='high')
        for i in range(MAX_ADVISORIES+1):
            self.incident(f'advisory{i}',metadata={'ml_advisory':True})
        critical=self.incident('critical',severity='critical',last_seen=self.at-timedelta(days=1))
        report=self.report()
        self.assertEqual(report['incidents'][0]['incident_id'],critical.pk)
        self.assertEqual(len(report['incidents']),MAX_INCIDENTS)
        self.assertEqual(len(report['advisories']),MAX_ADVISORIES)
        self.assertTrue(report['coverage']['incident_pool_truncated'])
        self.assertTrue(report['coverage']['advisory_pool_truncated'])
        output=io.StringIO()
        call_command('prioritize_incidents','--source','docker','--resource','critical',stdout=output)
        self.assertEqual(json.loads(output.getvalue())['incidents'][0]['incident_id'],critical.pk)
        with self.settings(OPSHUB_ML_INCIDENT_ENABLED=False),self.assertRaises(CommandError):
            call_command('prioritize_incidents',stdout=io.StringIO())
        with patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':'hosted'}),self.assertRaises(ValueError):
            self.report()
