"""Minimal identity-bound Docker inspect evidence. Never store raw inspect or secrets."""
import re
from datetime import datetime

HEX = re.compile(r'[a-f0-9]{64}\Z')
STAMP = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z\Z')


def lifetime(value):
    if not isinstance(value, str) or not STAMP.fullmatch(value):
        raise ValueError("Invalid Docker lifetime")
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def projection(details, cid, name, inspected_at):
    """Call only after a successful inspect. List/stats/logs cannot substitute."""
    try:
        if not HEX.fullmatch(cid) or details['Id'] != cid or details['Name'] != '/' + name:
            return None
        state = details['State']
        labels = details['Config']['Labels']
        environment = labels['com.opshub.environment']
        if environment not in ('development', 'staging') or labels['com.opshub.remediation'] != 'enabled':
            return None
        count = details['RestartCount']
        if type(count) is not int or not 0 <= count < 2**31:
            return None
        if any(type(state[k]) is not bool for k in ('Running', 'Paused', 'Restarting', 'OOMKilled')):
            return None
        started = state['StartedAt']
        lifetime(started)
        health = state.get('Health')
        health = None if health is None else health['Status']
        if health not in (None, 'starting', 'healthy', 'unhealthy'):
            return None
        if state['Status'] not in ('created', 'running', 'paused', 'restarting', 'removing', 'exited', 'dead'):
            return None
        return {'version': 1, 'container_id': cid, 'environment': environment,
                'started_at': started, 'inspected_at': inspected_at.isoformat(),
                'restart_count': count, 'status': state['Status'], 'health': health,
                'running': state['Running'], 'paused': state['Paused'],
                'restarting': state['Restarting'], 'oom_killed': state['OOMKilled']}
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
