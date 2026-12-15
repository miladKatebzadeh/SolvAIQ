from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.incidents.models import Incident, IncidentEvent, MLSignalRecord
from apps.incidents.ml_signal_review import capture, review
from apps.incidents.test_ml_signal_review import Fixture, SETTINGS
from apps.dashboard.models import DiagnosticJob
from apps.incidents.test_blast_radius import config


@override_settings(**{**SETTINGS,'OPSHUB_INTELLIGENCE_DASHBOARD_ENABLED':True,
    'OPSHUB_RAG_GRAPH_ENABLED':False,'OPSHUB_BLAST_RADIUS_ENABLED':False})
class IntelligenceTests(Fixture,TestCase):
    def setUp(self):
        super().setUp()
        users=get_user_model().objects
        self.user=users.create_user('intelligence-operator',is_staff=True)
        self.user.user_permissions.add(*Permission.objects.filter(codename__in=[
            'view_incident','view_mlsignalrecord','add_mlsignalrecord','change_mlsignalrecord',
            'add_incident','change_incident','add_diagnosticjob']))
        self.other=users.create_user('intelligence-other',is_staff=True)
        self.viewer=users.create_user('intelligence-viewer',is_staff=True)
        self.viewer.user_permissions.add(*Permission.objects.filter(codename__in=['view_incident','view_mlsignalrecord']))
        self.incident=Incident.objects.create(source='docker',resource='api',severity='high',
            fingerprint='intelligence-api',title='Memory pressure',first_seen=self.at-timedelta(minutes=1),last_seen=self.at)
        self.url=reverse('dashboard:intelligence')
        self.client.force_login(self.user)

    def decision(self,signal,action,confirm='yes',client=None):
        return (client or self.client).post(reverse('dashboard:intelligence_review',args=[signal]),
            {'action':action,'confirm':confirm})

    def test_access_feature_hosted_and_read_only_permissions(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code,302)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code,403)
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(self.url).status_code,200)
        self.assertNotContains(self.client.get(self.url),'Capture current signals')
        self.assertEqual(self.client.post(reverse('dashboard:intelligence_capture'),{'confirm':'yes'}).status_code,403)
        self.assertEqual(self.decision('a'*64,'dismiss').status_code,403)
        with self.settings(OPSHUB_INTELLIGENCE_DASHBOARD_ENABLED=False):
            self.assertEqual(self.client.get(self.url).status_code,404)
        with patch.dict('os.environ',{'OPSHUB_WORKSPACE_ID':'hosted'}):
            # Hosted request guards may reject before the local UI view (403).
            # Both layers must deny access; neither may render or mutate data.
            self.assertIn(self.client.get(self.url).status_code,(403,404))
            self.assertIn(self.client.post(reverse('dashboard:intelligence_capture'),
                {'confirm':'yes'}).status_code,(403,404))
            self.assertEqual(MLSignalRecord.objects.count(),0)

    def test_overview_filters_own_jobs_and_get_no_mutation(self):
        capture()
        own=DiagnosticJob.objects.create(owner=self.user,incident=self.incident,question='Own private question',status='complete')
        other=DiagnosticJob.objects.create(owner=self.other,incident=self.incident,question='OTHER PRIVATE',status='complete')
        before=list(MLSignalRecord.objects.values())
        page=self.client.get(self.url,{'source':'docker','resource':'api'})
        self.assertContains(page,'Incident triage queue')
        self.assertContains(page,'predictive_threshold')
        self.assertContains(page,'z_score')
        self.assertContains(page,'score: 4')
        self.assertContains(page,reverse('dashboard:diagnostic_detail',args=[own.pk]))
        self.assertNotContains(page,reverse('dashboard:diagnostic_detail',args=[other.pk]))
        self.assertNotContains(page,'PRIVATE')
        self.assertEqual(before,list(MLSignalRecord.objects.values()))
        self.assertEqual(Incident.objects.count(),1)
        self.assertNotContains(self.client.get(self.url,{'source':'jenkins'}),'predictive_threshold')
        self.assertEqual(self.client.get(self.url,{'source':'invalid'}).status_code,400)
        self.assertEqual(self.client.get(self.url,{'resource':' api'}).status_code,400)

    def test_capture_and_decision_require_csrf_and_confirmation(self):
        strict=Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        url=reverse('dashboard:intelligence_capture')
        self.assertEqual(strict.post(url,{'confirm':'yes'}).status_code,403)
        self.assertEqual(strict.get(self.url).status_code,200)
        token=strict.cookies['csrftoken'].value
        self.assertEqual(strict.post(url,{'csrfmiddlewaretoken':token,'confirm':'no'}).status_code,400)
        self.assertEqual(strict.post(url,{'csrfmiddlewaretoken':token,'confirm':'yes','resource':'api'}).status_code,302)
        self.assertEqual(MLSignalRecord.objects.count(),5)
        sid=self.id('z_score')
        self.assertEqual(self.decision(sid,'promote',client=strict).status_code,403)
        self.assertEqual(self.decision(sid,'promote','no').status_code,400)
        self.assertEqual(self.client.get(reverse('dashboard:intelligence_review',args=[sid])).status_code,405)
        self.assertEqual(MLSignalRecord.objects.get(pk=sid).state,'pending')

    def test_review_attribution_advisory_and_idempotence(self):
        capture()
        sid=self.id('z_score')
        self.assertEqual(self.decision(sid,'promote').status_code,302)
        record=MLSignalRecord.objects.get(pk=sid)
        self.assertEqual(record.state,'promoted')
        self.assertEqual(record.decision_actor,'user:'+str(self.user.pk))
        self.assertEqual(record.incident.events.get(event_type='created').actor,record.decision_actor)
        self.assertEqual(self.decision(sid,'promote').status_code,302)
        self.assertEqual(record.incident.events.count(),1)
        self.assertEqual(self.decision(self.id('input_drift'),'promote').status_code,302)
        self.assertEqual(MLSignalRecord.objects.get(kind='input_drift').state,'pending')
        self.assertEqual(self.decision(self.id('ewma'),'dismiss').status_code,302)
        self.assertEqual(MLSignalRecord.objects.get(kind='ewma').decision_actor,record.decision_actor)
        page=self.client.get(self.url)
        self.assertContains(page,'Advisory #'+str(record.incident_id))
        self.assertContains(page,'user:'+str(self.user.pk))

    def test_stale_promotion_and_permission_recheck(self):
        capture()
        sid=self.id('z_score')
        self.baseline.observed_at=self.at-timedelta(seconds=1)
        self.baseline.save(update_fields=['observed_at'])
        self.assertEqual(self.decision(sid,'promote').status_code,302)
        self.assertEqual(MLSignalRecord.objects.get(pk=sid).state,'pending')
        self.user.user_permissions.remove(Permission.objects.get(codename='add_incident'))
        self.assertEqual(self.decision(sid,'promote').status_code,403)
        self.assertEqual(self.decision(sid,'dismiss').status_code,302)
        self.assertEqual(MLSignalRecord.objects.get(pk=sid).state,'dismissed')

    def test_detail_correlations_and_declared_exposure(self):
        event=IncidentEvent.objects.create(incident=self.incident,event_type='created')
        IncidentEvent.objects.filter(pk=event.pk).update(created_at=self.at+timedelta(microseconds=1))
        prior=IncidentEvent.objects.create(incident=self.incident,event_type='occurrence')
        IncidentEvent.objects.filter(pk=prior.pk).update(created_at=self.at-timedelta(seconds=1))
        graph=config([('api','docker','api'),('web','docker','web')],[('web','api')])
        with self.settings(OPSHUB_RAG_GRAPH_ENABLED=True,OPSHUB_BLAST_RADIUS_ENABLED=True,OPSHUB_RAG_GRAPH_JSON=graph):
            page=self.client.get(reverse('dashboard:intelligence_detail',args=[self.incident.pk]))
        self.assertContains(page,'Recent temporal associations')
        self.assertContains(page,'Event #'+str(prior.pk))
        self.assertContains(page,'Declared downstream: 1')
        self.assertContains(page,'api → web')
        self.assertEqual(self.client.get(reverse('dashboard:intelligence_detail',args=[999999])).status_code,404)

    def test_cli_identity_preserved(self):
        capture()
        review(self.id('z_score'),'promote')
        self.assertEqual(MLSignalRecord.objects.get(kind='z_score').decision_actor,'local-signal-operator')
