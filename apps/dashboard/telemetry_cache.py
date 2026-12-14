"""Short-lived JSON presentation cache; Redis failure falls back to SQL."""
import json
import logging
import os

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.utils.dateparse import parse_datetime
from redis import Redis

logger = logging.getLogger(__name__)
KEY = 'opshub:local:telemetry:v1'


def client():
    if not settings.OPSHUB_TELEMETRY_CACHE_URL or os.getenv('OPSHUB_WORKSPACE_ID'):
        return None
    return Redis.from_url(settings.OPSHUB_TELEMETRY_CACHE_URL,
        socket_timeout=0.3, socket_connect_timeout=0.3, retry_on_timeout=False)


def _decode(raw):
    data = json.loads(raw)
    data['generated_at'] = parse_datetime(data['generated_at'])
    for name, field in [('sources', 'stamp'), ('containers', 'timestamp'), ('builds', 'updated_at'), ('metrics', 'updated_at')]:
        for row in data[name]:
            if row[field]:
                row[field] = parse_datetime(row[field])
    return data


def snapshot(load):
    if not settings.OPSHUB_TELEMETRY_CACHE_URL or os.getenv('OPSHUB_WORKSPACE_ID'):
        return load()
    try:
        redis = client()
        raw = redis.get(KEY)
        if raw:
            return _decode(raw)
    except Exception:
        return load()
    data = load()
    try:
        redis.set(KEY, json.dumps(data, cls=DjangoJSONEncoder), ex=settings.OPSHUB_TELEMETRY_CACHE_TTL)
    except Exception:
        pass
    return data


def invalidate():
    try:
        redis = client()
        if redis is not None:
            redis.delete(KEY)
    except Exception:
        pass  # Bounded TTL remains the fallback.
