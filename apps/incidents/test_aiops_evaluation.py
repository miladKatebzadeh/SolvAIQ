import io
import json
import os
import tempfile
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.test import TestCase, SimpleTestCase, override_settings
from django.utils import timezone

from apps.dashboard.models import DiagnosticJob
from .models import Incident, IncidentEvent, MLSignalRecord
from .signals import _signal
from .aiops_evaluation import parse_dataset, evaluate, report_digest, EvaluationError, distribution, MAX_EVENTS


def case(key, start, *, resource='api', failure=True, recovery=None, expected=None, labels=None):
    return {'id':key,'source':'docker','resource':resource,'start':start.isoformat(),
        'end':(start+timedelta(seconds=120)).isoformat(),'failure':failure,
        'recovered_at':(start+timedelta(seconds=recovery)).isoformat() if recovery is not None else None,
        'correlation_event_ids':expected,'diagnostic_labels':labels or []}


def encoded(*cases):
    return json.dumps({'version':1,'cases':list(cases)}).encode()


class DatasetTests(SimpleTestCase):
    def test_schema_and_overlap(self):
        start=timezone.now()-timedelta(hours=1)
        a=case('a',start)
        b=case('b',start+timedelta(seconds=120))
        parsed,digest=parse_dataset(encoded(a,b))
        self.assertEqual(len(parsed),2)
        self.assertEqual(len(digest),64)
        invalid=[
            encoded(a,case('b',start+timedelta(seconds=119))),
            encoded(a,a),
            encoded(a|{'failure':1}),
            encoded(a|{'recovered_at':start.isoformat(),'failure':False}),
            encoded(a|{'start':'2026-01-01T10:00:00'}),
            encoded(a|{'correlation_event_ids':[True]}),
            encoded(a|{'correlation_event_ids':[2,2]}),
            encoded(a|{'diagnostic_labels':[{'job_id':1,'report_sha256':'a'*64,'correct':1}]}),
            b'{"version":1,"version":1,"cases":[]}',
            b'{}',
        ]
        for raw in invalid:
            with self.subTest(raw=raw),self.assertRaises(EvaluationError):
                parse_dataset(raw)
        self.assertEqual(distribution([])['mean_seconds'],None)
        self.assertEqual(distribution([1,2,3,4])['p95_seconds'],4)
        self.assertEqual(distribution([1,2,3,4])['p50_seconds'],2)


@override_settings(OPSHUB_ML_INCIDENT_ENABLED=True,OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True,
    OPSHUB_DJANGO_UI_ENABLED=True,OPSHUB_RAG_GRAPH_ENABLED=False)
class AIOpsEvaluationTests(TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':''})
        env.start()
        self.addCleanup(env.stop)
        self.now=timezone.now()
        self.start=self.now-timedelta(hours=2)
        self.user=get_user_model().objects.create_user('eval-owner',is_staff=True)
        self.root=self.incident('api')

    def incident(self,resource,**kwargs):
        return Incident.objects.create(source='docker',resource=resource,
            fingerprint='eval-'+str(Incident.objects.count()),title='PRIVATE title',
            description='PRIVATE description',first_seen=self.start,last_seen=self.start,**kwargs)

    def event(self,incident,at,kind='created'):
        event=IncidentEvent.objects.create(incident=incident,event_type=kind,payload={'secret':'PRIVATE'})
        IncidentEvent.objects.filter(pk=event.pk).update(created_at=at)
        return event.pk

    def job(self,incident,created,status='complete',engine='ok'):
        job=DiagnosticJob.objects.create(owner=self.user,incident=incident,
            question='PRIVATE question',status=status,result={'engine_status':engine,'summary':'PRIVATE answer'},
            started_at=created+timedelta(seconds=2) if status!='queued' else None,
            finished_at=created+timedelta(seconds=7) if status in ('complete','failed') else None)
        DiagnosticJob.objects.filter(pk=job.pk).update(created_at=created)
        return job

    def run_cases(self,*rows,**kwargs):
        cases,_=parse_dataset(encoded(*rows))
        return evaluate(cases,now=self.now,**kwargs)

    def test_labeled_windows_latency_quality_and_deduplication(self):
        s=self.start
        prior=self.event(self.root,s-timedelta(seconds=10),'occurrence')
        self.event(self.root,s-timedelta(seconds=5),'occurrence')
        external=self.event(self.incident('db'),s-timedelta(seconds=1))
        self.event(self.root,s+timedelta(seconds=10))
        self.event(self.root,s+timedelta(seconds=11),'occurrence')
        self.event(self.incident('api'),s+timedelta(seconds=20))
        self.event(self.root,s+timedelta(seconds=80),'reopened')
        self.event(self.incident('api',metadata={'ml_advisory':True}),s+timedelta(seconds=3))
        self.event(self.incident('negative'),s+timedelta(seconds=1))
        success=self.job(self.root,s+timedelta(seconds=12))
        self.job(self.root,s+timedelta(seconds=15),status='failed',engine='error')
        self.job(self.root,s+timedelta(seconds=18),status='queued')
        self.job(self.root,s+timedelta(seconds=5))
        label={'job_id':success.pk,'report_sha256':report_digest(success.result),'correct':True}
        before=list(IncidentEvent.objects.values())
        report=self.run_cases(case('positive',s,recovery=60,expected=[prior,external],labels=[label]),
            case('miss',s,resource='missing',recovery=40,expected=[]),
            case('false_alarm',s,resource='negative',failure=False),
            case('normal',s,resource='normal',failure=False))
        self.assertEqual(report['classification'],{'tp':1,'fp':1,'fn':1,'tn':1,
            'precision':.5,'recall':.5,'false_positive_rate':.5,'f1':.5})
        durations=report['durations']
        self.assertEqual(durations['mttd']['mean_seconds'],10)
        self.assertEqual(durations['mttd']['count'],1)
        self.assertEqual(durations['labeled_time_to_restore']['mean_seconds'],50)
        self.assertEqual(durations['detected_to_labeled_restore']['mean_seconds'],50)
        self.assertEqual(durations['diagnostic_queue']['mean_seconds'],2)
        self.assertEqual(durations['diagnostic_run']['mean_seconds'],5)
        self.assertEqual(durations['diagnostic_end_to_end']['mean_seconds'],7)
        self.assertEqual(durations['detection_to_diagnostic_complete']['mean_seconds'],9)
        self.assertEqual(report['deduplication']['additional_incident_ids'],1)
        self.assertEqual(report['deduplication']['multi_incident_rate'],1)
        self.assertEqual(report['correlation']['tp'],1)
        self.assertEqual(report['correlation']['fp'],1)
        self.assertEqual(report['correlation']['fn'],1)
        self.assertEqual(report['correlation']['no_anchor'],1)
        self.assertEqual(report['diagnostic_quality']['accuracy'],1)
        self.assertEqual(report['coverage']['diagnostic_failed'],1)
        self.assertEqual(report['coverage']['diagnostic_unfinished'],1)
        self.assertEqual(report['coverage']['diagnostic_pre_detection_excluded'],1)
        self.assertEqual(report['coverage']['late_event_records'],1)
        self.assertNotIn('PRIVATE',json.dumps(report))
        self.assertEqual(before,list(IncidentEvent.objects.values()))
        self.assertFalse(report['execution_authorized'])

    def test_linked_advisory_excluded_even_without_marker_and_late_detection(self):
        s=self.start
        linked=self.incident('api')
        observed=s+timedelta(seconds=1)
        sig=_signal(source='docker',resource='api',kind='z_score',metric='cpu_percent',
            observed_at=observed,expires_at=observed+timedelta(minutes=5),
            origin={'baseline_resource':'api','lifetime_sha256':'a'*64})
        MLSignalRecord.objects.create(signal_id=sig['signal_id'],resource='api',kind='z_score',
            observed_at=observed,expires_at=observed+timedelta(minutes=5),snapshot=sig,
            state='promoted',decided_at=self.now,incident=linked)
        self.event(linked,observed)
        self.event(self.root,s+timedelta(seconds=50))
        result=self.run_cases(case('late',s,recovery=40))
        self.assertEqual(result['classification']['fn'],1)
        self.assertEqual(result['coverage']['late_event_records'],1)
        self.assertIsNone(result['durations']['mttd']['mean_seconds'])
        self.assertIsNone(result['classification']['false_positive_rate'])

    def test_dependencies_and_wrong_labels(self):
        s=self.start
        anchor=self.event(self.root,s+timedelta(seconds=10))
        dep=self.event(self.incident('db'),s+timedelta(seconds=1))
        future=self.event(self.incident('db'),s+timedelta(seconds=20))
        row=case('x',s,expected=[dep])
        graph=json.dumps({'version':1,'nodes':[{'id':x,'source':'docker','resource':x,
            'document_ids':[]} for x in ('api','db')],'edges':[{'from':'api','to':'db','relation':'depends_on'}]})
        self.assertEqual(self.run_cases(row)['correlation']['recall'],0)
        with self.settings(OPSHUB_RAG_GRAPH_ENABLED=True,OPSHUB_RAG_GRAPH_JSON=graph):
            self.assertEqual(self.run_cases(row,include_dependencies=True)['correlation']['recall'],1)
        for bad in ([anchor],[future],[999999]):
            with self.assertRaises(EvaluationError):
                self.run_cases(case('bad',s,expected=bad))
        job=self.job(self.root,s+timedelta(seconds=12))
        label={'job_id':job.pk,'report_sha256':'0'*64,'correct':True}
        with self.assertRaises(EvaluationError):
            self.run_cases(case('bad',s,labels=[label]))

    def test_caps_command_and_hosted_guard(self):
        s=self.start
        raw=encoded(case('normal',s,failure=False))
        with tempfile.NamedTemporaryFile() as dataset:
            dataset.write(raw)
            dataset.flush()
            output=io.StringIO()
            call_command('evaluate_aiops',dataset.name,stdout=output)
            report=json.loads(output.getvalue())
            self.assertEqual(report['classification']['tn'],1)
            self.assertEqual(len(report['dataset_sha256']),64)
            with patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':'hosted'}),self.assertRaises(CommandError):
                call_command('evaluate_aiops',dataset.name,stdout=io.StringIO())
            with self.settings(OPSHUB_ML_INCIDENT_ENABLED=False),self.assertRaises(CommandError):
                call_command('evaluate_aiops',dataset.name,stdout=io.StringIO())
        with self.assertRaises(EvaluationError):
            self.run_cases(case('future',self.now))
        IncidentEvent.objects.bulk_create([IncidentEvent(incident=self.root,event_type='created')
            for _ in range(MAX_EVENTS+1)])
        IncidentEvent.objects.filter(incident=self.root).update(created_at=s)
        with self.assertRaises(EvaluationError):
            self.run_cases(case('overflow',s))
