import io
import json
import os
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.incidents.models import Incident, IncidentEvent, MLSignalRecord
from apps.incidents.signals import _signal
from apps.incidents.signal_correlation import correlate, MAX_PER_CHANNEL


@override_settings(OPSHUB_ML_INCIDENT_ENABLED=True, OPSHUB_DJANGO_UI_ENABLED=True,
    OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True, OPSHUB_RAG_GRAPH_ENABLED=False)
class CorrelationTests(TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':''})
        env.start()
        self.addCleanup(env.stop)
        self.end=timezone.now()-timedelta(minutes=10)
        self.now=timezone.now()+timedelta(seconds=1)
        self.incident=self.make_incident('docker','api')
        self.anchor=self.event(self.incident,0)

    def make_incident(self,source,resource,**kwargs):
        return Incident.objects.create(source=source,resource=resource,
            fingerprint=f'{source}:{resource}:{Incident.objects.count()}',
            title='PRIVATE title',description='PRIVATE description',first_seen=self.end,
            last_seen=self.end,**kwargs)

    def event(self,incident,lag,event_type='created'):
        row=IncidentEvent.objects.create(incident=incident,event_type=event_type,
            message='PRIVATE message',payload={'secret':'PRIVATE payload'})
        IncidentEvent.objects.filter(pk=row.pk).update(created_at=self.end-timedelta(seconds=lag))
        row.refresh_from_db()
        return row

    def ml(self,kind,lag=0,resource='api',lifetime='a'*64,metric='cpu_percent',
           state='pending',incident=None):
        at=self.end-timedelta(seconds=lag)
        expires=at+timedelta(minutes=5)
        origin={'baseline_resource':resource,'lifetime_sha256':lifetime}
        signal=_signal(source='docker',resource=resource,kind=kind,
            metric=None if kind=='isolation_forest' else metric,
            observed_at=at,expires_at=expires,origin=origin,values={'secret':'PRIVATE'})
        return MLSignalRecord.objects.create(signal_id=signal['signal_id'],resource=resource,
            kind=kind,observed_at=at,expires_at=expires,snapshot=signal,state=state,
            decided_at=None if state=='pending' else self.now,incident=incident)

    def report(self,**kwargs):
        return correlate(event_id=self.anchor.pk,now=self.now,**kwargs)

    def test_same_resource_lookback_grouping_and_read_only(self):
        prior=self.event(self.incident,300,'occurrence')
        self.event(self.incident,301)
        self.event(self.incident,-1)
        self.event(self.incident,20,'resolved')
        self.event(self.make_incident('docker','API'),10)
        self.event(self.make_incident('jenkins','api'),10)
        first=self.ml('z_score',60)
        second=self.ml('ewma',60)
        self.ml('isolation_forest',60,state='dismissed')
        self.ml('z_score',-1)
        before=list(MLSignalRecord.objects.values())
        report=self.report()
        group=report['groups'][0]
        self.assertEqual(report['status'],'matched')
        self.assertEqual(group['event_count'],1)
        self.assertEqual(group['ml_signal_count'],2)
        self.assertEqual(group['ml_observation_count'],1)
        self.assertEqual({x['signal_id'] for x in group['evidence'] if x['kind']!='incident_event'},
            {first.pk,second.pk})
        self.assertEqual(group['evidence'][-1]['provenance']['event_id'],prior.pk)
        self.assertTrue(all(x['expired_at_analysis'] for x in group['evidence'] if 'observation_group' in x))
        self.assertFalse(report['execution_authorized'])
        self.assertNotIn('PRIVATE',json.dumps(report,allow_nan=False))
        self.assertEqual(before,list(MLSignalRecord.objects.values()))

    def test_ml_anchor_same_observation_and_lifetime(self):
        anchor=self.ml('z_score')
        sibling=self.ml('ewma')
        self.ml('isolation_forest',30,lifetime='b'*64)
        report=correlate(signal_id=anchor.pk,now=self.now)
        group=report['groups'][0]
        evidence=[x for x in group['evidence'] if 'observation_group' in x]
        self.assertEqual([x['signal_id'] for x in evidence],[sibling.pk])
        self.assertTrue(evidence[0]['same_observation_as_anchor'])
        self.assertEqual(evidence[0]['lag_seconds'],0)
        self.assertEqual(group['coverage']['skipped'],1)

    def test_advisory_events_never_corroborate_their_own_signal(self):
        advisory=self.make_incident('docker','api',metadata={'ml_advisory':True})
        marked=self.event(advisory,2)
        linked=self.make_incident('docker','api')
        linked_event=self.event(linked,2)
        self.ml('z_score',3,state='promoted',incident=linked)
        report=self.report()
        self.assertEqual(report['groups'][0]['event_count'],0)
        self.assertEqual(report['groups'][0]['ml_signal_count'],1)
        for row in (marked,linked_event):
            with self.assertRaises(ValueError):
                correlate(event_id=row.pk,now=self.now)

    def test_invalid_identity_and_dismissed_anchor(self):
        row=self.ml('z_score',5)
        row.snapshot['resource']='different'
        row.save(update_fields=['snapshot'])
        self.assertEqual(self.report()['groups'][0]['coverage']['skipped'],1)
        with self.assertRaises(ValueError):
            correlate(signal_id=row.pk,now=self.now)
        dismissed=self.ml('ewma',5,state='dismissed')
        with self.assertRaises(ValueError):
            correlate(signal_id=dismissed.pk,now=self.now)

    def test_dependency_direction_bounds_and_independent_caps(self):
        nodes=[{'id':key,'source':'docker','resource':key,'document_ids':[]}
               for key in ('api','db','storage','outside','consumer')]
        edges=[{'from':left,'to':right,'relation':'depends_on'}
               for left,right in [('api','db'),('db','api'),('db','storage'),
                                  ('storage','outside'),('consumer','api')]]
        config=json.dumps({'version':1,'nodes':nodes,'edges':edges})
        for key in ('db','storage','outside','consumer'):
            self.event(self.make_incident('docker',key),10)
        self.ml('z_score',10,resource='db')
        for i in range(MAX_PER_CHANNEL+1):
            self.event(self.incident,i+1)
        with self.settings(OPSHUB_RAG_GRAPH_ENABLED=True,OPSHUB_RAG_GRAPH_JSON=config):
            result=self.report(include_dependencies=True)
            self.assertEqual(result['graph_status'],'mapped')
            self.assertEqual([x['resource'] for x in result['groups']],['api','db','storage'])
            self.assertEqual(result['groups'][2]['path'],['api','db','storage'])
            self.assertEqual(result['groups'][1]['event_count'],1)
            self.assertEqual(result['groups'][1]['ml_signal_count'],1)
            self.assertTrue(result['groups'][0]['coverage']['events_truncated'])
            self.assertEqual(result['groups'][0]['event_count'],MAX_PER_CHANNEL)
        self.assertEqual(len(self.report()['groups']),1)
        with self.assertRaises(ValueError):
            self.report(include_dependencies=True)

    def test_command_scope_and_empty_result(self):
        self.assertEqual(self.report()['status'],'no_match')
        output=io.StringIO()
        call_command('correlate_signals','--event-id',str(self.anchor.pk),stdout=output)
        self.assertEqual(json.loads(output.getvalue())['algorithm'],'typed_temporal_dependency_v1')
        with self.assertRaises(CommandError):
            call_command('correlate_signals','--event-id',str(self.anchor.pk),'--seconds','0',stdout=io.StringIO())
        with self.settings(OPSHUB_ML_INCIDENT_ENABLED=False),self.assertRaises(ValueError):
            self.report()
        with patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':'hosted'}),self.assertRaises(ValueError):
            self.report()
