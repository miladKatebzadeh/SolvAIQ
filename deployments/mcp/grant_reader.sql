-- Run as the database owner in the intended OpsHub database.
-- Create a NEW dedicated login role opshub_mcp_reader first, with no memberships.
-- Never grant this role all tables, table ownership or write privileges.
BEGIN;
GRANT USAGE ON SCHEMA public TO opshub_mcp_reader;
GRANT SELECT (id, source, resource, title, severity, status, first_seen, last_seen, occurrence_count)
    ON public.incidents_incident TO opshub_mcp_reader;
GRANT SELECT (source, last_success)
    ON public.collector_sourceheartbeat TO opshub_mcp_reader;
GRANT SELECT (id, container_name, status, cpu_percent, mem_usage_mb, oom_killed, restart_count, timestamp)
    ON public.docker_metrics TO opshub_mcp_reader;
GRANT SELECT (id, job_name, build_number, result, duration_ms, updated_at)
    ON public.jenkins_builds TO opshub_mcp_reader;
COMMIT;
