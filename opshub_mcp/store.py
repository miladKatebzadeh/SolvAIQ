"""Bounded, fixed SQL projections. No raw logs, metadata, credentials or writes."""
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
import math

import psycopg2
from psycopg2.extras import RealDictCursor

logger = logging.getLogger(__name__)
SOURCES = {
    'docker': ('docker',),
    'jenkins': ('jenkins',),
    'prometheus': ('prometheus_metrics', 'prometheus_alerts'),
    'alertmanager': ('alertmanager',),
}
INCIDENT_COLUMNS = 'id, source, resource, title, severity, status, first_seen, last_seen, occurrence_count'


class StoreError(RuntimeError):
    pass


def safe_number(value):
    return value if value is not None and math.isfinite(value) else None


def stamp(value):
    return value.isoformat() if value else None


def incident_view(row):
    return {**row, 'first_seen': stamp(row['first_seen']), 'last_seen': stamp(row['last_seen'])}


class Store:
    def __init__(self, config):
        self.config = config

    @contextmanager
    def cursor(self):
        conn = None
        try:
            conn = psycopg2.connect(self.config.dsn, connect_timeout=5,
                application_name='opshub-mcp-reader',
                options='-c statement_timeout=3000 -c lock_timeout=1000 -c idle_in_transaction_session_timeout=5000 -c search_path=pg_catalog -c default_transaction_read_only=on')
            conn.set_session(readonly=True, autocommit=False, isolation_level='REPEATABLE READ')
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute('SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls FROM pg_catalog.pg_roles WHERE rolname = current_user')
                role = cursor.fetchone()
                if not role or any(role.values()):
                    raise StoreError('MCP requires a dedicated unprivileged database reader.')
                yield cursor
        except psycopg2.Error:
            # Do not expose database DSNs, SQL errors, or credentials to MCP clients.
            logger.warning('MCP database query unavailable.')
            raise StoreError('Operational data is temporarily unavailable.') from None
        finally:
            if conn is not None:
                conn.close()

    def _authorized(self, incident_id):
        if type(incident_id) is not int or incident_id not in self.config.incident_ids:
            raise StoreError('Incident not available in this server scope.')

    def _incident(self, cursor, incident_id):
        self._authorized(incident_id)
        cursor.execute(f'SELECT {INCIDENT_COLUMNS} FROM public.incidents_incident WHERE id = %s',
            (incident_id,))
        row = cursor.fetchone()
        if row is None:
            raise StoreError('Incident not available in this server scope.')
        return dict(row)

    def list_incidents(self, limit, active_only):
        if type(limit) is not int or not 1 <= limit <= 25 or type(active_only) is not bool:
            raise StoreError('Invalid list parameters.')
        with self.cursor() as cursor:
            cursor.execute(f'SELECT {INCIDENT_COLUMNS} FROM public.incidents_incident '
                'WHERE id = ANY(%s) AND (%s = FALSE OR status <> %s) '
                'ORDER BY last_seen DESC, id DESC LIMIT %s',
                (list(self.config.incident_ids), active_only, 'resolved', limit))
            return [incident_view(dict(row)) for row in cursor.fetchall()]

    def get_incident(self, incident_id):
        self._authorized(incident_id)
        with self.cursor() as cursor:
            return incident_view(self._incident(cursor, incident_id))

    @staticmethod
    def _heartbeats(cursor, source):
        cursor.execute('SELECT source, last_success FROM public.collector_sourceheartbeat WHERE source = ANY(%s)',
            (list(SOURCES.get(source, ())),))
        stamps = {row['source']: row['last_success'] for row in cursor.fetchall()}
        now = datetime.now(timezone.utc)
        return [{'source': key, 'last_success': stamp(stamps.get(key)),
            'age_seconds': max(0, int((now-stamps[key]).total_seconds())) if stamps.get(key) else None}
            for key in SOURCES.get(source, ())]

    def get_source_freshness(self, incident_id):
        self._authorized(incident_id)
        with self.cursor() as cursor:
            incident = self._incident(cursor, incident_id)
            return {'incident_id': incident_id, 'heartbeats': self._heartbeats(cursor, incident['source']),
                'note': 'Collection heartbeat age, not a live service health or recovery verdict.'}

    def get_resource_observation(self, incident_id):
        self._authorized(incident_id)
        with self.cursor() as cursor:
            incident = self._incident(cursor, incident_id)
            source, resource = incident['source'], incident['resource']
            row = None
            if source == 'docker':
                # Match the latest successfully collected fleet snapshot, not a historical name.
                cursor.execute('SELECT container_name, status, cpu_percent, mem_usage_mb, oom_killed, restart_count, timestamp '
                    'FROM public.docker_metrics WHERE container_name = %s AND timestamp = '
                    '(SELECT last_success FROM public.collector_sourceheartbeat WHERE source = %s) '
                    'ORDER BY id DESC LIMIT 1', (resource, 'docker'))
                found = cursor.fetchone()
                if found:
                    row = dict(found)
                    row['timestamp'] = stamp(row['timestamp'])
                    for key in ('cpu_percent', 'mem_usage_mb'):
                        row[key] = safe_number(row[key])
            elif source == 'jenkins':
                cursor.execute('SELECT job_name, build_number, result, duration_ms, updated_at '
                    'FROM public.jenkins_builds WHERE job_name = %s AND updated_at IS NOT NULL '
                    'ORDER BY build_number DESC, updated_at DESC, id DESC LIMIT 1', (resource,))
                found = cursor.fetchone()
                if found:
                    row = dict(found)
                    row['updated_at'] = stamp(row['updated_at'])
            # Prometheus alert names are not unique time-series identities.
            # Do not infer label scope or expose unrelated series.
            return {'incident_id': incident_id, 'source': source, 'resource': resource,
                'observation': row, 'heartbeats': self._heartbeats(cursor, source),
                'note': ('Latest stored observation for the resource name; not necessarily the original failing event or live state.'
                    if source in ('docker', 'jenkins') else
                    'Metric/alert series observation is not exposed until label identity binding is implemented.')}


    def get_remediation_status(self, incident_id):
        """Latest recorded plan only. Never grant approval or derive recovery."""
        self._authorized(incident_id)
        with self.cursor() as cursor:
            incident = self._incident(cursor, incident_id)
            cursor.execute(
                'SELECT plan_id, recorded_state, schema_version, created_at, updated_at, expires_at, '
                'scope_matches, recovery_status, recovery_checked_at, recovery_deadline, '
                'check_status, check_finished_at, statement_timestamp() AS observed_at '
                'FROM public.opshub_mcp_workflow_status WHERE incident_id = %s '
                'ORDER BY created_at DESC, plan_id DESC LIMIT 1', (incident_id,))
            row = cursor.fetchone()
            result = {'incident_id': incident_id, 'incident_status': incident['status'],
                'plan': None, 'execution_authorized': False,
                'note': 'Recorded workflow state only. Django revalidates policy and permissions. '
                    'A stored recovery status is not current recovery evidence or authorization.'}
            if not row:
                return result
            row = dict(row)
            state = row['recorded_state']
            if state not in ('proposed', 'approved', 'rejected', 'expired', 'cancelled',
                    'invalidated', 'manual', 'verify', 'verification_passed', 'verification_failed'):
                raise StoreError('Unknown workflow state.')
            effective = state
            if state in ('proposed', 'approved'):
                if not row['expires_at'] or row['expires_at'] <= row['observed_at']:
                    effective = 'expired'
                elif not row['scope_matches'] or incident['status'] == 'resolved':
                    effective = 'invalidated'
            recovery = row['recovery_status']
            if recovery not in (None, 'pending', 'unknown', 'unhealthy', 'observing',
                    'recovered', 'expired', 'recurred', 'invalid'):
                recovery = 'unknown'
            check = row['check_status']
            if check not in (None, 'ready', 'running', 'complete', 'failed', 'cancelled', 'abandoned'):
                check = 'unknown'
            result['plan'] = {
                'plan_id': row['plan_id'], 'schema_version': row['schema_version'],
                'recorded_state': state, 'effective_state': effective,
                'scope_matches': row['scope_matches'] is True,
                'created_at': stamp(row['created_at']), 'updated_at': stamp(row['updated_at']),
                'expires_at': stamp(row['expires_at']), 'observed_at': stamp(row['observed_at']),
                'isolated_check_status': check, 'isolated_check_finished_at': stamp(row['check_finished_at']),
                'recorded_recovery_status': recovery,
                'recovery_checked_at': stamp(row['recovery_checked_at']),
                'recovery_deadline': stamp(row['recovery_deadline']),
            }
            return result
