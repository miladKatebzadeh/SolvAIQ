"""Read-only collector projections and fixed, isolated subprocess protocol."""
import json
import math
from datetime import timedelta
from pathlib import Path
import subprocess
import sys

from django.conf import settings
from django.utils import timezone

from apps.collector.models import DockerMetric, JenkinsBuild

FIELDS = {
    'review_evidence': {'characters': int, 'lines': int, 'failure_terms': int},
    'inspect_container': {'running': bool, 'oom': bool, 'restarts': int},
    'review_build': {'build': int, 'success': bool, 'duration_ms': int},
    'observe_metrics': {'samples': int, 'peak_cpu_percent': float, 'peak_memory_mb': float},
}


def supported(plan):
    return (settings.OPSHUB_ISOLATED_CHECKS_ENABLED and sys.platform == 'linux'
        and plan.schema_version == 2 and bool(plan.policy_snapshot)
        and bool(plan.action_snapshot) and all(
            row['effect'] == 'read_only' and row['kind'] in FIELDS
            and (row['kind'] != 'observe_metrics' or plan.scope['source'] == 'docker')
            for row in plan.action_snapshot))


def projection(item, now):
    kind = item['kind']
    resource = item['target']['resource']
    if kind == 'review_evidence':
        return [item['evidence_text']]
    if kind == 'review_build':
        return list(JenkinsBuild.objects.filter(job_name=resource, updated_at__lte=now)
            .order_by('-updated_at', '-pk').values_list('build_number', 'result', 'duration_ms')[:1])
    metrics = DockerMetric.objects.filter(container_name=resource, timestamp__lte=now).order_by('-timestamp', '-pk')
    if kind == 'inspect_container':
        return list(metrics.values_list('status', 'oom_killed', 'restart_count')[:1])
    if kind == 'observe_metrics':
        since = now - timedelta(minutes=item['parameters']['window_minutes'])
        return list(metrics.filter(timestamp__gte=since).values_list('cpu_percent', 'mem_usage_mb')[:200])
    raise ValueError


def check(item):
    kind = item['kind']
    try:
        rows = projection(item, timezone.now())
        if not rows:
            return {'kind': kind, 'status': 'no_data'}
        payload = json.dumps(dict(kind=kind, rows=rows), allow_nan=False).encode()
        if len(payload) > 16384:
            raise ValueError
        proc = subprocess.run([sys.executable, '-ISB', str(Path(__file__).with_name('check_worker.py').resolve())],
            cwd='/', env={}, close_fds=True, timeout=3, input=payload, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if len(proc.stdout) > 1024:
            raise ValueError
        result = json.loads(proc.stdout)
        if not isinstance(result, dict) or result.keys() != FIELDS[kind].keys():
            raise ValueError
        for key, expected in FIELDS[kind].items():
            value = result[key]
            if type(value) is not expected or not math.isfinite(value) or value < 0:
                raise ValueError
        return {'kind': kind, 'status': 'complete', 'summary': result}
    except subprocess.TimeoutExpired:
        return {'kind': kind, 'status': 'timeout'}
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError, RecursionError):
        return {'kind': kind, 'status': 'failed'}
