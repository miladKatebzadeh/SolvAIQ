-- Use a NEW dedicated LOGIN role opshub_mcp_audit_writer, with no memberships.
-- Run after Django migration audit.0002. Do not grant table ownership.
BEGIN;
GRANT USAGE ON SCHEMA public TO opshub_mcp_audit_writer;
GRANT INSERT ON public.audit_mcpcallevent TO opshub_mcp_audit_writer;
COMMIT;
