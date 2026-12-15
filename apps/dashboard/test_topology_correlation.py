import json
import os
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.incidents.models import Incident, IncidentEvent
from apps.incidents.topology import MAX_PER_NODE, correlate


def graph(nodes, edges):
    return json.dumps(dict(version=1, nodes=[
        dict(id=n, source='docker', resource=n, document_ids=[]) for n in nodes],
        edges=[{'from': a, 'to': b, 'relation': 'depends_on'} for a, b in edges]))


CONFIG = graph(['api', 'db', 'disk', 'host', 'client'], [
    ('client', 'api'), ('api', 'db'), ('db', 'api'), ('db', 'disk'), ('disk', 'host')])


@override_settings(OPSHUB_RAG_GRAPH_ENABLED=True, OPSHUB_CONTROLLED_WORKFLOW_ENABLED=True,
                   OPSHUB_DJANGO_UI_ENABLED=True, OPSHUB_RAG_GRAPH_JSON=CONFIG)
class CorrelationTests(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, OPSHUB_WORKSPACE_ID='')
        env.start()
        self.addCleanup(env.stop)
        self.now = timezone.now()
        self.anchor = self.event('api')

    def event(self, resource, lag=0, kind='created', source='docker'):
        incident, _ = Incident.objects.get_or_create(fingerprint=source + resource, defaults=dict(
            source=source, resource=resource, title='private', first_seen=self.now, last_seen=self.now))
        event = IncidentEvent.objects.create(incident=incident, event_type=kind,
                                             message='private', payload={'secret': 'private'})
        IncidentEvent.objects.filter(pk=event.pk).update(created_at=self.now - timedelta(seconds=lag))
        return event.pk

    def test_paths_cycle_and_provenance(self):
        db = self.event('db', 300, 'reopened')
        disk = self.event('disk', 0, 'occurrence')
        self.event('host')
        self.event('client')
        self.event('api')
        out = StringIO()
        with self.assertNumQueries(3):
            call_command('correlate_incident_events', event_id=self.anchor, stdout=out)
        self.assertNotIn('private', out.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual(report['status'], 'matched')
        direct, indirect = report['correlations']
        self.assertEqual(direct['events'][0]['lag_seconds'], 300)
        self.assertEqual(direct['events'][0]['event_id'], db)
        self.assertEqual(indirect['path'], ['api', 'db', 'disk'])
        self.assertEqual(indirect['events'][0]['event_id'], disk)

    def test_exclusions(self):
        self.event('db', -1)
        self.event('db', 301)
        self.event('db', source='jenkins')
        self.event('DB')
        for kind in ('resolved', 'handoff', 'status_changed'):
            self.event('db', kind=kind)
        self.assertEqual(correlate(self.anchor)['status'], 'no_match')

    def test_unmapped(self):
        event = self.event('unknown')
        with self.assertNumQueries(1):
            self.assertEqual(correlate(event)['status'], 'unmapped')

    def test_bounded_independent_results(self):
        ids = [self.event('db') for _ in range(MAX_PER_NODE + 1)]
        self.event('disk')
        result = correlate(self.anchor)
        self.assertEqual(result['truncated_nodes'], ['db'])
        direct, indirect = result['correlations']
        self.assertEqual([e['event_id'] for e in direct['events']], ids[:0:-1])
        self.assertEqual(indirect['node'], 'disk')

    def test_invalid_anchor_and_window(self):
        resolved = self.event('db', kind='resolved')
        for pk, seconds in [(resolved, 5), (0, 5), (2**63, 1), (self.anchor, 0), (self.anchor, 3601)]:
            with self.assertRaises(CommandError):
                call_command('correlate_incident_events', event_id=pk, seconds=seconds)

    def test_configuration_guard(self):
        with self.assertNumQueries(0):
            for name in ('OPSHUB_RAG_GRAPH_ENABLED', 'OPSHUB_CONTROLLED_WORKFLOW_ENABLED',
                         'OPSHUB_DJANGO_UI_ENABLED', 'OPSHUB_RAG_GRAPH_JSON'):
                with override_settings(**{name: False}), self.assertRaises(ValueError):
                    correlate(self.anchor)
            with patch.dict(os.environ, OPSHUB_WORKSPACE_ID='workspace'), self.assertRaises(ValueError):
                correlate(self.anchor)

    def test_traversal_bound_is_visible(self):
        dependencies = [f'db{i}' for i in range(15)]
        raw = graph(['api', *dependencies], [('api', node) for node in dependencies])
        with override_settings(OPSHUB_RAG_GRAPH_JSON=raw):
            report = correlate(self.anchor)
        self.assertTrue(report['traversal_truncated'])
        self.assertEqual(len(report['checked_nodes']), 11)
