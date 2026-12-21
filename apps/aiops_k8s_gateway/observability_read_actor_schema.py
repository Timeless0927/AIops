"""Phase records bind to the call's durable grant authorizer, not its owner."""
from .gateway_db import register_migrations

SCHEMA_VERSION = 95
MIGRATIONS = ((SCHEMA_VERSION, """
DROP TRIGGER observability_read_phase_link;
CREATE TRIGGER observability_read_phase_link BEFORE INSERT ON observability_read_phase_records
WHEN NOT EXISTS (SELECT 1 FROM tool_calls c JOIN tool_grants g ON g.id=c.tool_grant_id
 JOIN tool_sessions s ON s.id=g.tool_session_id JOIN admin_audit a ON a.id=NEW.authorization_audit
 JOIN tool_grant_authorizations ga ON ga.grant_id=g.id
 WHERE c.id=NEW.call_id AND c.request_id=NEW.request_id AND c.state='admitted'
 AND a.request_id=c.request_id AND a.action='mcp_integration_invoke_authorized' AND a.result='success'
 AND a.actor_id=ga.actor_id
 AND json_extract(NEW.canonical,'$.call_id')=c.id
 AND json_extract(NEW.canonical,'$.b_authorization.audit_ref')=a.id
 AND json_extract(NEW.canonical,'$.b_authorization.actor')=ga.actor_id
 AND json_extract(NEW.canonical,'$.record_key.authenticated_gateway')=NEW.authenticated_gateway
 AND json_extract(NEW.canonical,'$.record_key.gateway_startup_id')=NEW.startup_id
 AND json_extract(NEW.canonical,'$.record_key.request_id')=NEW.request_id
 AND json_extract(NEW.canonical,'$.record_key.phase')=NEW.phase)
BEGIN SELECT RAISE(ABORT,'read phase call audit mismatch'); END;
"""),)
register_migrations(MIGRATIONS)
