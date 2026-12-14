"""Minimal application readiness; not an infrastructure health guarantee."""
from django.conf import settings
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe


@never_cache
@require_safe
def ready(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
        if 'celery' in (settings.OPSHUB_DIAGNOSTIC_BACKEND, settings.OPSHUB_KNOWLEDGE_BACKEND,
                settings.OPSHUB_COLLECTOR_BACKEND):
            from redis import Redis
            with Redis.from_url(settings.CELERY_BROKER_URL, socket_timeout=1,
                    socket_connect_timeout=1, retry_on_timeout=False) as redis:
                redis.ping()
    except Exception:
        return JsonResponse({'status': 'not_ready'}, status=503)
    return JsonResponse({'status': 'ready'})
