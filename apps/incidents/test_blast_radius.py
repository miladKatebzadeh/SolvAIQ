import io
import json
import os
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import TestCase, SimpleTestCase, override_settings
from django.utils import timezone

from apps.knowledge.graph_retrieval import parse_graph
from .blast_radius import analyze, downstream, MAX_RETURNED, MAX_RECORDS
from .models import Incident, MLSignalRecord
from .signals import _signal


def config(nodes, edges):
    return json.dumps({'version':1,'nodes':[
        {'id':key,'source':source,'resource':resource,'document_ids':[]}
        for key,source,resource in nodes],
        'edges':[{'from':a,'to':b,'relation':'depends_on'} for a,b in edges]})


class DownstreamTests(SimpleTestCase):
    def test_reverse_direction_cycles_and_deterministic_shortest_path(self):
        nodes=[(k,'docker',k) for k in ('db','api','worker','web','disk')]
        edges=[('api','db'),('worker','db'),('web','api'),('web','worker'),
            ('db','disk'),('api','web')]
        paths=downstream(parse_graph(config(nodes,edges)),'db')
        self.assertEqual(paths,{'db':('db',),'api':('db','api'),
            'worker':('db','worker'),'web':('db','api','web')})
        self.assertEqual(paths,downstream(parse_graph(config(nodes[::-1],edges[::-1])),'db'))


@override_settings(OPSHUB_BLAST_RADIUS_ENABLED=True,OPSHUB_RAG_GRAPH_ENABLED=True,
    OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True,OPSHUB_DJANGO_UI_ENABLED=True)
class BlastRadiusTests(TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':''})
        env.start()
        self.addCleanup(env.stop)
        self.now=timezone.now()
        self.root=self.incident('db-private')
        self.raw=config([('db','docker','db-private'),('api','docker','api-private'),
            ('worker','jenkins','worker-private'),('disk','docker','disk-private')],
            [('api','db'),('worker','api'),('db','disk')])
        override=override_settings(OPSHUB_RAG_GRAPH_JSON=self.raw)
        override.enable()
        self.addCleanup(override.disable)

    def incident(self,resource,source='docker',**extra):
        fields={'first_seen':self.now-timedelta(hours=1),'last_seen':self.now-timedelta(seconds=10)}
        fields.update(extra)
        return Incident.objects.create(source=source,resource=resource,
            fingerprint=f'blast-{Incident.objects.count()}',title='PRIVATE title',
            description='PRIVATE description',**fields)

    def report(self):
        return analyze(self.root.pk,now=self.now)

    def test_ledger_distinguishes_recent_older_and_advisory(self):
        actual=self.incident('api-private')
        older=self.incident('worker-private','jenkins',last_seen=self.now-timedelta(minutes=6))
        self.incident('api-private',metadata={'ml_advisory':True})
        linked=self.incident('api-private')
        at=self.now-timedelta(seconds=10)
        sig=_signal(source='docker',resource='api-private',kind='z_score',metric='cpu_percent',
            observed_at=at,expires_at=at+timedelta(minutes=5),
            origin={'baseline_resource':'api-private','lifetime_sha256':'a'*64})
        MLSignalRecord.objects.create(signal_id=sig['signal_id'],resource='api-private',
            kind='z_score',observed_at=at,expires_at=at+timedelta(minutes=5),snapshot=sig,
            state='promoted',decided_at=self.now,incident=linked)
        self.incident('api-private',status='resolved')
        self.incident('api-private',last_seen=self.now+timedelta(seconds=1))
        self.incident('API-private')
        self.incident('api-private','jenkins')
        before=list(Incident.objects.values())
        report=self.report()
        self.assertEqual(report['declared_downstream_count'],2)
        self.assertEqual(report['omitted_downstream_count'],0)
        self.assertEqual([n['node'] for n in report['nodes']],['api','worker'])
        api,worker=report['nodes']
        self.assertEqual(api['ledger']['state'],'recent_active_record')
        self.assertEqual([x['incident_id'] for x in api['ledger']['records']],[actual.pk])
        self.assertEqual(worker['path'],['db','api','worker'])
        self.assertEqual(worker['ledger']['state'],'older_active_record')
        self.assertEqual(worker['ledger']['records'][0]['incident_id'],older.pk)
        self.assertNotIn('PRIVATE',json.dumps(report))
        self.assertNotIn('api-private',json.dumps(report))
        self.assertFalse(report['execution_authorized'])
        self.assertEqual(report['remediation_assessment'],'declared_dependents_require_review')
        self.assertEqual(before,list(Incident.objects.values()))

    def test_unmapped_and_isolated_are_not_safety_proof(self):
        with self.settings(OPSHUB_RAG_GRAPH_JSON=config([('x','docker','x')],[])):
            report=self.report()
            self.assertEqual(report['status'],'unmapped')
            self.assertIsNone(report['declared_downstream_count'])
        with self.settings(OPSHUB_RAG_GRAPH_JSON=config([('db','docker','db-private')],[])):
            report=self.report()
            self.assertEqual(report['declared_downstream_count'],0)
            self.assertEqual(report['remediation_assessment'],'unknown_no_declared_dependents')
            self.assertFalse(report['execution_authorized'])

    def test_fanout_and_depth_and_ledger_cap(self):
        nodes=[('db','docker','db-private')]+[(f'n{i:02d}','docker',f'n{i:02d}') for i in range(20)]
        edges=[(f'n{i:02d}','db') for i in range(16)]+[
            ('n16','n00'),('n17','n16'),('n18','n17'),('n19','n18')]
        for _ in range(MAX_RECORDS+1):
            self.incident('n00')
        with self.settings(OPSHUB_RAG_GRAPH_JSON=config(nodes,edges)):
            report=self.report()
            self.assertEqual(report['declared_downstream_count'],20)
            self.assertEqual(len(report['nodes']),MAX_RETURNED)
            self.assertEqual(report['omitted_downstream_count'],20-MAX_RETURNED)
            self.assertTrue(report['nodes'][0]['ledger']['truncated'])
            self.assertEqual(len(report['nodes'][0]['ledger']['records']),MAX_RECORDS)
        with self.settings(OPSHUB_RAG_GRAPH_JSON=config(nodes[:1]+nodes[17:],
                [('n16','db'),('n17','n16'),('n18','n17'),('n19','n18')])):
            report=self.report()
            self.assertEqual(report['declared_downstream_count'],4)
            self.assertEqual(report['returned_downstream_count'],3)
            self.assertEqual(report['omitted_downstream_count'],1)

    def test_command_and_gates(self):
        output=io.StringIO()
        call_command('analyze_blast_radius','--incident-id',str(self.root.pk),stdout=output)
        self.assertEqual(json.loads(output.getvalue())['root'],'db')
        with self.settings(OPSHUB_BLAST_RADIUS_ENABLED=False),self.assertRaises(CommandError):
            call_command('analyze_blast_radius','--incident-id',str(self.root.pk),stdout=io.StringIO())
        with patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':'hosted'}),self.assertRaises(ValueError):
            self.report()
        self.root.status='resolved'
        self.root.save(update_fields=['status'])
        with self.assertRaises(ValueError):
            self.report()

    def test_advisory_root_remains_advisory(self):
        self.root.metadata={'ml_advisory':True}
        self.root.save(update_fields=['metadata'])
        self.assertEqual(self.report()['root_lane'],'advisory')
