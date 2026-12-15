-- Optional phase 6 projection. Apply as the trusted database owner after all
-- Django migrations. Do not grant access to underlying workflow tables.
BEGIN;
CREATE OR REPLACE VIEW public.opshub_mcp_workflow_status
WITH (security_barrier = true) AS
SELECT p.id AS plan_id, p.incident_id, p.state AS recorded_state,
       p.schema_version, p.created_at, p.updated_at, p.expires_at,
       (p.scope = jsonb_build_object(
          'incident_id', i.id, 'fingerprint', i.fingerprint,
          'source', i.source, 'resource', i.resource, 'severity', i.severity,
          'occurrences', i.occurrence_count, 'occurrence_key', i.last_occurrence_key
       )) AS scope_matches,
       r.status AS recovery_status, r.checked_at AS recovery_checked_at,
       r.deadline AS recovery_deadline,
       c.status AS check_status, c.finished_at AS check_finished_at
FROM public.dashboard_remediationplan p
JOIN public.incidents_incident i ON i.id = p.incident_id
LEFT JOIN public.dashboard_recoverycheck r ON r.plan_id = p.id
LEFT JOIN public.dashboard_isolatedrun c ON c.plan_id = p.id;
REVOKE ALL ON public.opshub_mcp_workflow_status FROM PUBLIC;
GRANT SELECT ON public.opshub_mcp_workflow_status TO opshub_mcp_reader;
COMMIT;
