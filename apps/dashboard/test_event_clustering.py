import json
from datetime import timedelta
from io import StringIO

from django.core.management import call_command, CommandError
from django.test import TestCase
from django.utils import timezone

from apps.incidents.clustering import cluster_events, MAX_EVENTS
from apps.incidents.models import Incident, IncidentEvent


class ClusteringTests(TestCase):
    def test_density_reachability_and_border(self):
        start = timezone.now()
        rows = [dict(id=i, incident_id=i % 2, incident__source='docker',
                     incident__resource='web', created_at=start + timedelta(seconds=t))
                for i, t in enumerate([0, 5, 10, 15, 21, 30, 30, 30])]
        report = cluster_events(rows[::-1], 5, 3)
        self.assertEqual(report, cluster_events(rows, 5, 3))
        self.assertEqual([g['event_ids'] for g in report['clusters']], [[0, 1, 2, 3], [5, 6, 7]])
        self.assertEqual(report['clusters'][0]['incident_ids'], [0, 1])
        self.assertEqual(report['noise_event_ids'], [4])

    def test_sparse_chain_and_partition_isolation(self):
        start = timezone.now()
        rows = [dict(id=i, incident_id=1, incident__source='docker',
                     incident__resource='web', created_at=start + timedelta(seconds=i))
                for i in range(5)]
        self.assertFalse(cluster_events(rows, 1, 4)['clusters'])
        rows[0]['incident__source'] = 'jenkins'
        rows[1]['incident__resource'] = 'db'
        rows[2]['incident__resource'] = ' '
        self.assertFalse(cluster_events(rows)['clusters'])

    def test_bounds(self):
        for kwargs in ({'hours': 0}, {'hours': 169}, {'epsilon_seconds': -1},
                       {'min_samples': 1}, {'min_samples': 501}):
            with self.assertRaises(CommandError):
                call_command('cluster_incident_events', **kwargs)
        with self.assertRaises(ValueError):
            cluster_events([{}] * (MAX_EVENTS + 1))


class ClusterReportTests(TestCase):
    def setUp(self):
        now = timezone.now()
        self.incident = Incident.objects.create(fingerprint='a', source='docker',
            resource='web', first_seen=now, last_seen=now, title='private title')

    def report(self, **opts):
        out = StringIO()
        call_command('cluster_incident_events', stdout=out, **opts)
        self.assertNotIn('private', out.getvalue())
        return json.loads(out.getvalue())

    def test_signal_selection_read_only(self):
        for kind in IncidentEvent.EventType.values:
            IncidentEvent.objects.create(incident=self.incident, event_type=kind,
                                         message='private', payload={'private': 1})
        old = IncidentEvent.objects.create(incident=self.incident, event_type='occurrence')
        IncidentEvent.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=2))
        with self.assertNumQueries(1):
            report = self.report(source='docker', resource='web')
        self.assertEqual(report['events_examined'], 3)
        self.assertEqual(report['clusters'][0]['count'], 3)
        self.assertFalse(report['truncated'])
        self.assertEqual(self.report(source='jenkins')['events_examined'], 0)
        self.assertEqual(self.report(resource='other')['events_examined'], 0)

    def test_cap_keeps_newest(self):
        IncidentEvent.objects.bulk_create([
            IncidentEvent(incident=self.incident, event_type='occurrence')
            for _ in range(MAX_EVENTS + 1)])
        report = self.report()
        self.assertTrue(report['truncated'])
        self.assertEqual(report['events_examined'], MAX_EVENTS)
        self.assertNotIn(IncidentEvent.objects.earliest('id').pk, report['clusters'][0]['event_ids'])
