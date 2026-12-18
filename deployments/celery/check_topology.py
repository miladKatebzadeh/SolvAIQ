"""Validate the exact hardened Compose profile using rendered JSON, not a live host."""
import json
import sys


EXPECTED_NETWORKS = {
    'postgres': {'database'},
    'redis': {'broker'},
    'cache': {'telemetry'},
    'migrate': {'database'},
    'setup-admin': {'database'},
    'web': {'database', 'broker', 'telemetry', 'integrations'},
    'diagnostics': {'database', 'broker', 'integrations'},
    'maintenance': {'database', 'broker', 'telemetry', 'integrations'},
    'knowledge': {'database', 'broker', 'integrations'},
    'collector': {'database', 'broker', 'telemetry', 'integrations'},
    'pdf': {'database', 'broker', 'integrations'},
    'beat': {'broker'},
    'flower': {'broker', 'management'},
}
INTERNAL_NETWORKS = {'database', 'broker', 'telemetry'}
EXPECTED_PORTS = {'web': 3000, 'flower': 5555}
EXPECTED_VOLUMES = {
    'postgres': {('postgres-data', '/var/lib/postgresql/data')},
    'redis': {('broker-data', '/data')},
}
APP_SERVICES = set(EXPECTED_NETWORKS) - {'postgres', 'redis', 'cache'}


def require(condition, reason):
    if not condition:
        # Never include values from rendered environment or arbitrary mounts.
        raise ValueError(reason)


def check(data):
    services = data['services']
    networks = data['networks']
    require(set(services) == set(EXPECTED_NETWORKS), 'Unexpected service set')
    require(set(networks) == INTERNAL_NETWORKS | {'integrations', 'management'},
            'Unexpected network set')
    for name, network in networks.items():
        require(network.get('internal', False) is (name in INTERNAL_NETWORKS),
                'Unexpected internal network policy: ' + name)
        require(not network.get('external') and not network.get('driver_opts')
                and network.get('driver') in (None, 'bridge'),
                'Unexpected network backend: ' + name)

    volumes = data.get('volumes', {})
    require(set(volumes) == {'postgres-data', 'broker-data'}, 'Unexpected volume set')
    for name, volume in volumes.items():
        require(not volume.get('external') and not volume.get('driver_opts')
                and volume.get('driver') in (None, 'local'),
                'Unexpected volume backend: ' + name)

    for name, service in services.items():
        require(set(service.get('networks', {})) == EXPECTED_NETWORKS[name],
                'Unexpected service network membership: ' + name)
        require(not any(service.get(key) for key in (
            'privileged', 'network_mode', 'pid', 'ipc', 'uts', 'userns_mode',
            'cap_add', 'devices', 'device_cgroup_rules', 'volumes_from', 'links',
            'external_links', 'provider', 'configs', 'secrets',
        )), 'Unsafe service configuration: ' + name)
        if 'integrations' not in EXPECTED_NETWORKS[name]:
            require(not service.get('extra_hosts'), 'Unexpected extra hosts: ' + name)

        ports = service.get('ports', [])
        target = EXPECTED_PORTS.get(name)
        require(len(ports) == (1 if target is not None else 0),
                'Unexpected published port count: ' + name)
        for port in ports:
            require(port.get('host_ip') == '127.0.0.1'
                    and port.get('target') == target
                    and port.get('protocol', 'tcp') == 'tcp',
                    'Unexpected published port policy: ' + name)

        mounts = service.get('volumes', [])
        expected = EXPECTED_VOLUMES.get(name, set())
        require(len(mounts) == len(expected), 'Unexpected mount count: ' + name)
        require(all(mount.get('type') == 'volume' and not mount.get('read_only')
                    and (mount.get('source'), mount.get('target')) in expected
                    for mount in mounts), 'Unexpected mount policy: ' + name)

        if name in APP_SERVICES:
            require(set(service.get('cap_drop', [])) == {'ALL'},
                    'Capability drop policy changed: ' + name)
            require(set(service.get('security_opt', [])) == {'no-new-privileges:true'},
                    'Security options changed: ' + name)
        else:
            require(not service.get('security_opt'),
                    'Unexpected data-service security option: ' + name)


if __name__ == '__main__':
    try:
        check(json.load(sys.stdin))
    except ValueError as exc:
        # A decode error can contain input text; don't print it.
        print('Static Compose isolation checks failed.', file=sys.stderr)
        if type(exc) is ValueError:
            print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except (TypeError, KeyError, AttributeError):
        print('Invalid rendered Compose structure.', file=sys.stderr)
        raise SystemExit(1) from None
    print('Static Compose isolation checks passed.')
