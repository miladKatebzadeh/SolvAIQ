import json
import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.incidents.models import Incident
from apps.knowledge.models import KnowledgeCollection, KnowledgeDocument
from apps.knowledge.graph_retrieval import parse_graph, traverse, retrieve, audit_projection, MAX_VISITED
from .models import DiagnosticJob
from .diagnostic_jobs import diagnose_job


def node(key, docs=(), resource=None):
    return {'id':key,'source':'docker','resource':resource or key,'document_ids':list(docs)}


def edge(left,right):
    return {'from':left,'to':right,'relation':'depends_on'}


def config(nodes,edges):
    return json.dumps({'version':1,'nodes':nodes,'edges':edges})


class GraphSchemaTests(SimpleTestCase):
    def test_directed_cycles_hops_and_determinism(self):
        nodes=[node(key) for key in ('api','db','cache','storage','outside','consumer')]
        edges=[edge('api','db'),edge('api','cache'),edge('db','api'),edge('db','storage'),
            edge('storage','outside'),edge('consumer','api')]
        paths,tree=traverse(parse_graph(config(nodes,edges)),'api')
        self.assertEqual(paths,{'api':('api',),'cache':('api','cache'),'db':('api','db'),
            'storage':('api','db','storage')})
        self.assertEqual(len(tree),3)
        self.assertEqual((paths,tree),traverse(parse_graph(config(nodes[::-1],edges[::-1])),'api'))

    def test_fanout_bound(self):
        nodes=[node('api')]+[node(f'n{i:02d}') for i in range(30)]
        edges=[edge('api',item['id']) for item in nodes[1:]]
        paths,tree=traverse(parse_graph(config(nodes,edges)),'api')
        self.assertEqual(len(paths),MAX_VISITED)
        self.assertEqual(len(tree),MAX_VISITED-1)

    def test_invalid_graphs_rejected(self):
        for raw in ('not JSON','{"version":1,"version":1,"nodes":[],"edges":[]}',
                config([node('api'),node('api')],[]),
                config([node('api'),node('db',resource='api')],[]),
                config([node('api')],[edge('api','missing')]),
                config([node('api')],[edge('api','api')]),
                config([node('api',[True])],[]),
                config([node('api',[1,1])],[]),
                config([node('api'),node('db')],[edge('api','db'),edge('api','db')]),
                config([node('api'),node('db')],[{**edge('api','db'),'relation':'causes'}]),
                config([node('api')|{'extra':'ignored?'}],[])):
            with self.subTest(raw=raw),self.assertRaisesRegex(ValueError,'Invalid OpsHub'):
                parse_graph(raw)


@override_settings(OPSHUB_DJANGO_UI_ENABLED=True,OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True,
    OPSHUB_RAG_GRAPH_ENABLED=True,OPSHUB_DIAGNOSTIC_MCP_ENABLED=False,
    OPSHUB_RAG_INCIDENT_MEMORY_ENABLED=False)
class GraphRetrievalTests(TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':''})
        env.start()
        self.addCleanup(env.stop)
        users=get_user_model().objects
        self.owner=users.create_user('graph-owner',is_staff=True)
        self.owner.user_permissions.add(*Permission.objects.filter(codename__in=[
            'add_diagnosticjob','add_remediationplan','change_incident','view_incident',
            'view_knowledgedocument','view_knowledgecollection']))
        self.other=users.create_user('graph-other',is_staff=True)
        self.other.user_permissions.set(self.owner.user_permissions.all())
        now=timezone.now()
        self.incident=Incident.objects.create(fingerprint='graph-incident',source='docker',
            resource='api-private-resource',title='Memory pressure',first_seen=now,last_seen=now)
        self.collection=KnowledgeCollection.objects.create(name='graph-runbooks')
        self.doc=self.make_doc('linked','Inspect memory pressure and oom counters.')
        self.archived=self.make_doc('archived','Memory pressure archived.',archived_at=now)
        self.unrelated=self.make_doc('unrelated','Release rollout instructions.')
        self.unlinked=self.make_doc('unlinked','Memory pressure unlinked.')
        self.outside=self.make_doc('outside','Memory pressure beyond two hops.')
        self.inbound=self.make_doc('inbound','Memory pressure downstream.')
        self.raw=config([node('api',resource='api-private-resource'),
            node('db',[self.doc.pk,self.archived.pk,self.unrelated.pk],resource='db-private-resource'),
            node('storage'),node('outside',[self.outside.pk]),node('consumer',[self.inbound.pk])],
            [edge('api','db'),edge('db','storage'),edge('storage','outside'),edge('consumer','api')])
        self.override=override_settings(OPSHUB_RAG_GRAPH_JSON=self.raw)
        self.override.enable()
        self.addCleanup(self.override.disable)

    def make_doc(self,key,body,**extra):
        return KnowledgeDocument.objects.create(collection=self.collection,external_id=key,
            title='Runbook',content=body,**extra)

    def job(self):
        return DiagnosticJob.objects.create(owner=self.owner,incident=self.incident,
            question='Investigate memory pressure',status='running')

    def test_relevant_linked_docs_only_and_safe_projection(self):
        data=retrieve(self.job(),self.owner)
        self.assertEqual(data['status'],'matched')
        self.assertEqual(data['root'],'api')
        self.assertEqual(data['nodes'],['api','db','storage'])
        self.assertEqual([r['document_id'] for r in data['references']],[self.doc.pk])
        self.assertEqual(data['references'][0]['path'],['api','db'])
        self.assertEqual(len(data['references'][0]['sha256']),64)
        self.assertNotIn('private-resource',json.dumps(data))
        self.assertNotIn('Inspect memory',json.dumps(audit_projection(data)))
        self.assertIn('Inspect memory',json.dumps(data))

    def test_owner_permissions_disabled_and_hosted(self):
        job=self.job()
        self.assertIsNone(retrieve(job,self.other))
        with self.settings(OPSHUB_RAG_GRAPH_ENABLED=False):
            self.assertIsNone(retrieve(job,self.owner))
        with patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':'hosted'}):
            self.assertIsNone(retrieve(job,self.owner))
        self.owner.user_permissions.remove(Permission.objects.get(codename='view_knowledgedocument'))
        self.owner.refresh_from_db()
        for key in ('_perm_cache','_user_perm_cache','_group_perm_cache'):
            self.owner.__dict__.pop(key,None)
        self.assertIsNone(retrieve(job,self.owner))

    def test_archive_and_exact_resource_match(self):
        job=self.job()
        self.collection.archived_at=timezone.now()
        self.collection.save(update_fields=['archived_at'])
        self.assertEqual(retrieve(job,self.owner)['references'],[])
        self.incident.resource='api'
        self.incident.save(update_fields=['resource'])
        job.incident.refresh_from_db()
        self.assertEqual(retrieve(job,self.owner)['status'],'unmapped')

    def test_job_and_ui_keep_citations_but_not_passages(self):
        job=self.job()
        with patch('apps.dashboard.diagnostic_jobs.diagnose',return_value={
                'engine_status':'ok','reply':'{}','user_report':{'summary':'Result'}}) as diagnose:
            report=diagnose_job(job.pk)
        passed=diagnose.call_args.kwargs['graph_context']
        self.assertIn('Inspect memory',passed['references'][0]['text'])
        self.assertFalse(diagnose.call_args.kwargs['allow_remediation'])
        self.assertEqual(report['graph_context'],audit_projection(passed))
        self.assertNotIn('text',report['graph_context']['references'][0])
        job.result=report
        job.status='complete'
        job.save(update_fields=['status','result'])
        self.client.force_login(self.owner)
        page=self.client.get(reverse('dashboard:diagnostic_detail',args=[job.pk]))
        self.assertContains(page,'Declared dependency graph')
        self.assertContains(page,'depends on')
        self.assertContains(page,'Document #'+str(self.doc.pk))
        self.assertNotContains(page,'Inspect memory pressure and oom counters')
