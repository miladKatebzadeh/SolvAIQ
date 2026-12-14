"""Scheduled collector: read-only collection, no diagnostic/remediation execution."""
import logging
import os
from contextlib import contextmanager
from datetime import timedelta

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import connection
from django.utils import timezone

from .models import CollectorCycle

logger = logging.getLogger(__name__)
# Stable PostgreSQL advisory lock namespace (one collector per database).
LOCK_ID = 0x4F5053485542434F


@contextmanager
def collection_lock():
    if connection.vendor != 'postgresql':
        raise RuntimeError('Scheduled collection requires PostgreSQL.')
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s)', [LOCK_ID])
        acquired = cursor.fetchone()[0]
    session = connection.connection
    try:
        yield session if acquired else None
    finally:
        if acquired:
            # A broken connection releases its server-side session lock. Never
            # attempt to unlock on an unrelated replacement connection.
            if connection.connection is session:
                try:
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT pg_advisory_unlock(%s)', [LOCK_ID])
                        if not cursor.fetchone()[0]:
                            connection.close()
                except Exception:
                    connection.close()
                    logger.warning('Collector lock connection closed after unlock failure')


@shared_task(name='opshub.collector.cycle', ignore_result=True,
    acks_late=True, reject_on_worker_lost=False, soft_time_limit=270, time_limit=300)
def collect_cycle():
    if settings.OPSHUB_COLLECTOR_BACKEND != 'celery' or os.getenv('OPSHUB_WORKSPACE_ID'):
        return
    from .tasks import StandaloneCollectorDaemon as collector
    from apps.incidents.services import sync_incidents_from_telemetry

    with collection_lock() as session:
        if session is None:
            return
        now = timezone.now()
        cycle, _ = CollectorCycle.objects.get_or_create(pk=1)
        if cycle.next_due and cycle.next_due > now:
            return
        # A killed process leaves a running marker, but its session lock is
        # released by PostgreSQL. The next due cycle may safely proceed.
        cycle.last_started = now
        cycle.next_due = now + timedelta(seconds=collector.scrape_interval())
        cycle.status = 'running'
        cycle.failed_steps = []
        cycle.save(update_fields=['last_started', 'next_due', 'status', 'failed_steps'])
        failed = []
        for name, operation in (
            ('docker', collector.collect_docker_data),
            ('jenkins', collector.collect_jenkins_data),
            ('prometheus', collector.collect_prometheus_data),
            ('incident_sync', sync_incidents_from_telemetry),
        ):
            if connection.connection is not session:
                raise RuntimeError('Collector database session changed; lock no longer assured.')
            try:
                operation()
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                failed.append(name)
                logger.exception('Scheduled collector step failed: %s', name)
        if connection.connection is not session:
            raise RuntimeError('Collector database session changed; lock no longer assured.')
        finished = timezone.now()
        CollectorCycle.objects.filter(pk=1).update(last_finished=finished,
            next_due=finished + timedelta(seconds=collector.scrape_interval()),
            status='partial' if failed else 'finished', failed_steps=failed)
        from apps.dashboard.telemetry_cache import invalidate
        invalidate()
        # "finished" means the cycle returned, NOT that every source is healthy.
        # SourceHeartbeat remains authoritative. Never call monitor_incident_daemon.
