import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.incidents.models import Incident
from apps.incidents.test_blast_radius import config
from .blast_radius_context import retrieve
from .diagnostic_jobs import diagnose_job
from .models import DiagnosticJob


@override_settings(OPSHUB_BLAST_RADIUS_ENABLED=True,OPSHUB_RAG_GRAPH_ENABLED=True,
    OPSHUB_DJANGO_UI_ENABLED=True,OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True,
    OPSHUB_DIAGNOSTIC_MCP_ENABLED=False,OPSHUB_RAG_INCIDENT_MEMORY_ENABLED=False,
    OPSHUB_ML_DIAGNOSTICS_ENABLED=False,
    OPSHUB_RAG_GRAPH_JSON=config([('db','docker','db'),('api','docker','api')],[('api','db')]))
class BlastRadiusContextTests(TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{'OPSHUB_WORKSPACE_ID':''})
        env.start()
        self.addCleanup(env.stop)
        self.owner=get_user_model().objects.create_user('blast-owner',is_staff=True)
        self.owner.user_permissions.add(*Permission.objects.filter(codename__in=[
            'add_diagnosticjob','add_remediationplan','change_incident','view_incident']))
        now=timezone.now()
        self.incident=Incident.objects.create(source='docker',resource='db',fingerprint='blast-root',
            title='Database issue',first_seen=now,last_seen=now)
        self.job=DiagnosticJob.objects.create(owner=self.owner,incident=self.incident,
            question='Investigate',status='running')

    def test_owner_permission_and_disabled(self):
        self.assertEqual(retrieve(self.job,self.owner)['declared_downstream_count'],1)
        other=get_user_model().objects.create_user('blast-other',is_staff=True)
        other.user_permissions.set(self.owner.user_permissions.all())
        self.assertIsNone(retrieve(self.job,other))
        with self.settings(OPSHUB_BLAST_RADIUS_ENABLED=False):
            self.assertIsNone(retrieve(self.job,self.owner))
        self.owner.user_permissions.remove(Permission.objects.get(codename='view_incident'))
        for key in ('_perm_cache','_user_perm_cache','_group_perm_cache'):
            self.owner.__dict__.pop(key,None)
        self.assertIsNone(retrieve(self.job,self.owner))

    def test_server_snapshot_not_sent_to_model_and_ui(self):
        with patch('apps.dashboard.diagnostic_jobs.diagnose',return_value={
            'engine_status':'ok','reply':'{}','user_report':{'summary':'Result'}}) as model:
            report=diagnose_job(self.job.pk)
        self.assertNotIn('blast_radius',model.call_args.kwargs)
        self.assertFalse(model.call_args.kwargs['allow_remediation'])
        self.assertEqual(report['blast_radius']['declared_downstream_count'],1)
        self.job.result=report
        self.job.status='complete'
        self.job.finished_at=timezone.now()
        self.job.save(update_fields=['result','status','finished_at'])
        self.client.force_login(self.owner)
        page=self.client.get(reverse('dashboard:diagnostic_detail',args=[self.job.pk]))
        self.assertContains(page,'Declared downstream exposure')
        self.assertContains(page,'db → api')
        self.assertContains(page,'advisory only')

    def test_scope_change_stops_diagnostic(self):
        def changed(*args,**kwargs):
            Incident.objects.filter(pk=self.incident.pk).update(occurrence_count=2)
            return {'status':'mapped'}
        with patch('apps.dashboard.blast_radius_context.analyze',side_effect=changed),patch(
                'apps.dashboard.diagnostic_jobs.diagnose') as model:
            with self.assertRaises(PermissionError):
                diagnose_job(self.job.pk)
            model.assert_not_called()
