import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.db import close_old_connections, connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from apps.collector.models import DockerBaseline, DockerMetric, SourceHeartbeat
from apps.dashboard.models import DiagnosticJob
from apps.dashboard.workflow import eligible, incident_scope
from apps.incidents.models import Incident, IncidentEvent, MLSignalRecord
from apps.incidents.ml_signal_review import capture, list_records, review, close, ReviewError
from apps.incidents.services import incident_fingerprint


SETTINGS = dict(OPSHUB_ML_INCIDENT_ENABLED=True, OPSHUB_DJANGO_UI_ENABLED=True,
    OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True, OPSHUB_STATISTICAL_ANOMALY_ENABLED=True,
    OPSHUB_ISOLATION_FOREST_ENABLED=True, OPSHUB_FORECAST_ENABLED=True,
    OPSHUB_PREDICTIVE_ALERTS_ENABLED=True, OPSHUB_DRIFT_ENABLED=True,
    OPSHUB_PREDICTIVE_LIMITS={'api':{'cpu_percent':100}}, OPSHUB_PREDICTIVE_SECONDS=60)


class Fixture:
    def setUp(self):
        super().setUp()
        env=patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':''})
        env.start()
        self.addCleanup(env.stop)
        self.at=timezone.now()-timedelta(seconds=2)
        self.baseline=DockerBaseline.objects.create(container_name='api',
            identity='PRIVATE-container:0',observed_at=self.at,history=[],
            result={'status':'anomaly','metrics':{'cpu_percent':{
                'value':95,'spike':True,'shift':True,'z_score':4,'ewma_score':5}},
                'isolation_forest':{'status':'anomaly','score':.8,'threshold':.6},
                'drift':{'status':'ready','threshold':.6,'metrics':{'cpu_percent':{
                    'ks':.8,'flagged':True,'mean_change':20}}},
                'predictive_alerts':{'cpu_percent':{'status':'active','limit':100,
                    'latest':95,'predicted':110,'horizon_seconds':60,
                    'since':(self.at-timedelta(seconds=10)).timestamp(),
                    'crossing_at':(self.at+timedelta(seconds=59)).timestamp(),
                    'expires_at':(self.at+timedelta(seconds=55)).timestamp()}}})
        self.metric=DockerMetric.objects.create(container_name='api',timestamp=self.at,
            status='running',restart_count=0,container_logs='PRIVATE log')
        SourceHeartbeat.objects.create(source='docker',last_success=self.at)

    def id(self,kind):
        return MLSignalRecord.objects.get(kind=kind).pk


@override_settings(**SETTINGS)
class MLSignalTests(Fixture,TestCase):
    def test_capture_is_idempotent_and_explicit_review_creates_advisory(self):
        self.assertEqual(capture()['captured'],5)
        self.assertEqual(capture()['captured'],0)
        self.assertEqual(Incident.objects.count(),0)
        self.assertNotIn('PRIVATE',json.dumps(list_records()))
        result=review(self.id('z_score'),'promote')
        incident=Incident.objects.get(pk=result['incident_id'])
        self.assertEqual(incident.severity,'low')
        self.assertTrue(incident.metadata['ml_advisory'])
        self.assertEqual(incident.occurrence_count,1)
        self.assertEqual(review(self.id('z_score'),'promote'),result)
        self.assertEqual(incident.events.count(),1)
        with self.assertRaises(ReviewError):
            review(self.id('z_score'),'dismiss')
        incident.status='investigating'
        incident.owner='operator'
        incident.save(update_fields=['status','owner'])
        self.assertEqual(review(self.id('ewma'),'promote')['incident_id'],incident.pk)
        incident.refresh_from_db()
        self.assertEqual((incident.status,incident.owner,incident.occurrence_count),
            ('investigating','operator',1))
        self.assertEqual(incident.events.count(),2)
        self.assertEqual(Incident.objects.count(),1)
        prediction=review(self.id('predictive_threshold'),'promote')
        self.assertNotEqual(prediction['incident_id'],incident.pk)
        self.assertEqual(Incident.objects.count(),2)

    def test_drift_dismiss_and_expiry(self):
        capture()
        with self.assertRaises(ReviewError):
            review(self.id('input_drift'),'promote')
        record=MLSignalRecord.objects.get(kind='z_score')
        with patch('django.utils.timezone.now',return_value=record.expires_at):
            self.assertEqual(next(x for x in list_records()['records'] if x['signal_id']==record.pk)
                ['effective_state'],'expired')
            with self.assertRaises(ReviewError):
                review(record.pk,'promote')
            self.assertEqual(review(record.pk,'dismiss')['state'],'dismissed')
        self.assertEqual(review(record.pk,'dismiss')['state'],'dismissed')
        self.assertEqual(Incident.objects.count(),0)

    def test_current_snapshot_config_and_ambiguity_rechecked(self):
        capture()
        sid=self.id('z_score')
        with self.settings(OPSHUB_STATISTICAL_ANOMALY_ENABLED=False), self.assertRaises(ReviewError):
            review(sid,'promote')
        with self.settings(OPSHUB_PREDICTIVE_LIMITS={'api':{'cpu_percent':200}}), self.assertRaises(ReviewError):
            review(self.id('predictive_threshold'),'promote')
        duplicate=DockerMetric.objects.create(container_name='api',timestamp=self.at,status='running')
        with self.assertRaises(ReviewError):
            review(sid,'promote')
        duplicate.delete()
        SourceHeartbeat.objects.filter(source='docker').update(last_success=self.at+timedelta(seconds=1))
        with self.assertRaises(ReviewError):
            review(sid,'promote')
        SourceHeartbeat.objects.filter(source='docker').update(last_success=self.at)
        DockerBaseline.objects.filter(pk='api').update(identity='other-lifetime:0')
        with self.assertRaises(ReviewError):
            review(sid,'promote')
        self.assertEqual(MLSignalRecord.objects.get(pk=sid).state,'pending')
        self.assertEqual(Incident.objects.count(),0)

    def test_snapshot_conflict_fails_closed(self):
        capture()
        self.baseline.result['metrics']['cpu_percent']['z_score']=6
        self.baseline.save(update_fields=['result'])
        with self.assertRaises(ReviewError):
            capture()
        with self.assertRaises(ReviewError):
            review(self.id('z_score'),'promote')
        self.assertEqual(MLSignalRecord.objects.get(kind='z_score').snapshot['values']['score'],4)

    def test_close_is_administrative_and_does_not_reopen(self):
        capture()
        pk=review(self.id('z_score'),'promote')['incident_id']
        ordinary=Incident.objects.create(source='docker',resource='api',
            fingerprint=incident_fingerprint('docker','api','container_not_running'),
            title='Stopped',first_seen=self.at,last_seen=self.at)
        with self.assertRaises(ReviewError):
            close(ordinary.pk)
        self.assertEqual(close(pk)['status'],'resolved')
        self.assertEqual(close(pk)['status'],'resolved')
        with self.assertRaises(ReviewError):
            review(self.id('ewma'),'promote')
        self.assertEqual(Incident.objects.get(pk=ordinary.pk).status,'open')
        self.assertEqual(IncidentEvent.objects.get(incident_id=pk,event_type='resolved').payload['closure'],
            'administrative')

    def test_advisory_cannot_become_remediation_plan(self):
        capture()
        pk=review(self.id('z_score'),'promote')['incident_id']
        incident=Incident.objects.get(pk=pk)
        owner=get_user_model().objects.create_user('signal-reviewer')
        job=DiagnosticJob.objects.create(owner=owner,incident=incident,question='Investigate',
            status=DiagnosticJob.Status.COMPLETE,finished_at=timezone.now(),
            result={'engine_status':'ok','evidence':['test evidence'],'review_scope':incident_scope(incident)})
        self.assertFalse(eligible(job))
        incident.metadata={}
        incident.save(update_fields=['metadata'])
        self.assertFalse(eligible(job))
        with self.settings(OPSHUB_ML_INCIDENT_ENABLED=False):
            self.assertFalse(eligible(job))

    def test_cli_and_feature_scope(self):
        out=io.StringIO()
        call_command('manage_ml_signals','capture','--resource','api',stdout=out)
        self.assertEqual(json.loads(out.getvalue())['captured'],5)
        out=io.StringIO()
        call_command('manage_ml_signals','review',self.id('z_score'),'--promote',stdout=out)
        self.assertEqual(json.loads(out.getvalue())['state'],'promoted')
        with self.settings(OPSHUB_ML_INCIDENT_ENABLED=False), self.assertRaises(CommandError):
            call_command('manage_ml_signals','list',stdout=io.StringIO())
        with patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':'hosted'}), self.assertRaises(ReviewError):
            capture()


@skipUnless(connection.vendor=='postgresql','PostgreSQL row-lock concurrency test')
@override_settings(**SETTINGS)
class MLSignalConcurrencyTests(Fixture,TransactionTestCase):
    def test_concurrent_different_signals_link_one_incident(self):
        capture()
        ids=[self.id('z_score'),self.id('ewma')]
        barrier=Barrier(2)
        def promote(sid):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return review(sid,'promote')['incident_id']
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(promote,ids))
        self.assertEqual(results[0],results[1])
        self.assertEqual(Incident.objects.count(),1)
        self.assertEqual(MLSignalRecord.objects.filter(state='promoted').count(),2)
