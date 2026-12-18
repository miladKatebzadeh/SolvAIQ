"""Synthetic rendered Compose fixtures; no Docker or network access."""
import copy
import unittest

from deployments.celery.check_topology import check


def fixture():
    memberships = {
        'postgres': ['database'], 'redis': ['broker'], 'cache': ['telemetry'],
        'migrate': ['database'], 'setup-admin': ['database'], 'beat': ['broker'],
        'flower': ['broker', 'management'],
        'web': ['database', 'broker', 'telemetry', 'integrations'],
        'maintenance': ['database', 'broker', 'telemetry', 'integrations'],
        'collector': ['database', 'broker', 'telemetry', 'integrations'],
        'diagnostics': ['database', 'broker', 'integrations'],
        'knowledge': ['database', 'broker', 'integrations'],
        'pdf': ['database', 'broker', 'integrations'],
    }
    services = {}
    for name, nets in memberships.items():
        service = {'networks': dict.fromkeys(nets)}
        if name not in ('postgres', 'redis', 'cache'):
            service.update(cap_drop=['ALL'], security_opt=['no-new-privileges:true'])
        services[name] = service
    for name, port in [('web', 3000), ('flower', 5555)]:
        services[name]['ports'] = [{'host_ip': '127.0.0.1', 'target': port,
                                    'published': str(port), 'protocol': 'tcp'}]
    for name, source, target in [('postgres', 'postgres-data', '/var/lib/postgresql/data'),
                                 ('redis', 'broker-data', '/data')]:
        services[name]['volumes'] = [{'type': 'volume', 'source': source, 'target': target}]
    return {'services': services,
            'networks': {name: {'internal': name in ('database', 'broker', 'telemetry')}
                         for name in ('database', 'broker', 'telemetry', 'integrations', 'management')},
            'volumes': {'postgres-data': {}, 'broker-data': {}}}


class TopologyTests(unittest.TestCase):
    def test_expected_profile(self):
        check(fixture())

    def test_altered_service_and_network_policy(self):
        alterations = [
            lambda d: d['services']['web']['networks'].update(management=None),
            lambda d: d['services']['setup-admin']['networks'].update(integrations=None),
            lambda d: d['services']['setup-admin'].update(extra_hosts=['host:host-gateway']),
            lambda d: d['services']['collector']['networks'].pop('telemetry'),
            lambda d: d['services'].update(extra={'networks': {'integrations': None}}),
            lambda d: d['networks']['database'].update(internal=False),
            lambda d: d['networks']['broker'].update(external=True),
            lambda d: d['networks']['integrations'].update(driver='host'),
            lambda d: d['services']['beat'].update(extra_hosts=['host:host-gateway']),
            lambda d: d['services']['web'].update(network_mode='host'),
            lambda d: d['services']['web'].update(ipc='host'),
            lambda d: d['services']['web'].update(cap_add=['SYS_ADMIN']),
            lambda d: d['services']['web'].update(cap_drop=[]),
            lambda d: d['services']['web'].update(security_opt=['seccomp:unconfined']),
            lambda d: d['services']['web'].update(devices=['/dev/kvm']),
            lambda d: d['services']['web'].update(volumes_from=['postgres']),
            lambda d: d['services']['postgres'].update(privileged=True),
            lambda d: d['services']['web']['ports'][0].update(host_ip='0.0.0.0'),
            lambda d: d['services']['web']['ports'][0].update(target=22),
            lambda d: d['services']['web']['ports'][0].update(protocol='udp'),
            lambda d: d['services']['web'].update(ports=[]),
            lambda d: d['services']['redis'].update(ports=copy.deepcopy(d['services']['web']['ports'])),
            lambda d: d['services']['web'].update(volumes=[{'type': 'bind', 'source': '/var/run/docker.sock'}]),
            lambda d: d['services']['redis']['volumes'][0].update(type='bind'),
            lambda d: d['volumes']['postgres-data'].update(driver_opts={'device': '/tmp'}),
        ]
        for index, alter in enumerate(alterations):
            with self.subTest(index=index):
                data = fixture()
                alter(data)
                with self.assertRaises(ValueError):
                    check(data)


if __name__ == '__main__':
    unittest.main()
