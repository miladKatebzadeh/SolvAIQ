"""Validate rendered Compose JSON without starting services."""
import json
import sys


def check(data):
    services = data['services']
    networks = data['networks']
    def membership(name):
        return set(services[name].get('networks', {}))
    for net, service in (('database', 'postgres'), ('broker', 'redis'), ('telemetry', 'cache')):
        if networks[net].get('internal') is not True or membership(service) != {net}:
            raise ValueError('Internal service network policy failed: ' + service)
    for name in services:
        service = services[name]
        if name not in ('web', 'flower') and service.get('ports'):
            raise ValueError('Unexpected published port: ' + name)
        for port in service.get('ports', []):
            if port.get('host_ip') != '127.0.0.1':
                raise ValueError('Non-loopback published port: ' + name)
        if (service.get('privileged') or service.get('network_mode') == 'host'
                or service.get('pid') == 'host'):
            raise ValueError('Unsafe container mode: ' + name)
        if any('docker.sock' in str(volume) for volume in service.get('volumes', [])):
            raise ValueError('Docker socket mount: ' + name)
    if membership('migrate') != {'database'} or membership('beat') != {'broker'}:
        raise ValueError('Control-plane network scope changed')
    if membership('flower') != {'broker', 'management'}:
        raise ValueError('Flower network scope changed')
    if any('default' in membership(name) for name in services):
        raise ValueError('Unexpected shared default network')


if __name__ == '__main__':
    check(json.load(sys.stdin))
    print('Static Compose isolation checks passed.')
