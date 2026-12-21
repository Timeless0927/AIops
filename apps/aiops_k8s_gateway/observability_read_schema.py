"""Gateway-owned request authority; historical source migrations stay immutable."""
SCHEMA_VERSION = 87
_SCHEMA = """
CREATE TABLE observability_read_ownership (
 call_id TEXT PRIMARY KEY NOT NULL REFERENCES tool_calls(id), request_id TEXT NOT NULL UNIQUE,
 request BLOB NOT NULL CHECK(length(request) BETWEEN 1 AND 65536),
 response BLOB NOT NULL CHECK(length(response) BETWEEN 1 AND 65536),
 canonical BLOB NOT NULL CHECK(length(canonical) BETWEEN 1 AND 262144),
 digest TEXT NOT NULL CHECK(length(digest)=64), retained_at TEXT NOT NULL
);
CREATE TABLE observability_read_phase_records (
 authenticated_gateway TEXT NOT NULL, startup_id TEXT NOT NULL, request_id TEXT NOT NULL,
 phase TEXT NOT NULL CHECK(phase IN ('ownership','main')),
 call_id TEXT NOT NULL REFERENCES tool_calls(id),
 ownership_call_id TEXT REFERENCES observability_read_ownership(call_id),
 digest TEXT NOT NULL UNIQUE CHECK(length(digest)=64),
 canonical BLOB NOT NULL CHECK(length(canonical) BETWEEN 1 AND 524288),
 local_deadline REAL NOT NULL, recorded_monotonic REAL NOT NULL,
 expires_at TEXT NOT NULL, authorization_audit INTEGER NOT NULL REFERENCES admin_audit(id),
 PRIMARY KEY(authenticated_gateway,startup_id,request_id,phase),
 CHECK(local_deadline>recorded_monotonic AND local_deadline<=recorded_monotonic+12),
 CHECK((phase='main' AND ownership_call_id=call_id AND ownership_call_id IS NOT NULL) OR
       (phase='ownership' AND ownership_call_id IS NULL))
);
CREATE TABLE observability_read_phase_lookups (
 authenticated_gateway TEXT NOT NULL, startup_id TEXT NOT NULL, request_id TEXT NOT NULL, phase TEXT NOT NULL,
 requester TEXT NOT NULL, lookup_id TEXT NOT NULL,
 input_digest TEXT NOT NULL CHECK(length(input_digest)=64),
 outcome_digest TEXT NOT NULL CHECK(length(outcome_digest)=64), claimed_at TEXT NOT NULL,
 PRIMARY KEY(authenticated_gateway,startup_id,request_id,phase), UNIQUE(requester,lookup_id),
 FOREIGN KEY(authenticated_gateway,startup_id,request_id,phase)
 REFERENCES observability_read_phase_records(authenticated_gateway,startup_id,request_id,phase)
);
CREATE TRIGGER observability_read_phase_link BEFORE INSERT ON observability_read_phase_records
WHEN NOT EXISTS (SELECT 1 FROM tool_calls c JOIN tool_grants g ON g.id=c.tool_grant_id
 JOIN tool_sessions s ON s.id=g.tool_session_id JOIN admin_audit a ON a.id=NEW.authorization_audit
 WHERE c.id=NEW.call_id AND c.request_id=NEW.request_id AND c.state='admitted'
 AND a.request_id=c.request_id AND a.action='mcp_integration_invoke_authorized' AND a.result='success'
 AND a.actor_id=s.actor_id
 AND json_extract(NEW.canonical,'$.call_id')=c.id
 AND json_extract(NEW.canonical,'$.b_authorization.audit_ref')=a.id
 AND json_extract(NEW.canonical,'$.b_authorization.actor')=s.actor_id
 AND json_extract(NEW.canonical,'$.record_key.authenticated_gateway')=NEW.authenticated_gateway
 AND json_extract(NEW.canonical,'$.record_key.gateway_startup_id')=NEW.startup_id
 AND json_extract(NEW.canonical,'$.record_key.request_id')=NEW.request_id
 AND json_extract(NEW.canonical,'$.record_key.phase')=NEW.phase)
BEGIN SELECT RAISE(ABORT,'read phase call audit mismatch'); END;
CREATE TRIGGER observability_read_ownership_link BEFORE INSERT ON observability_read_ownership
WHEN NOT EXISTS (SELECT 1 FROM tool_calls c JOIN observability_read_phase_records r ON r.call_id=c.id
 JOIN observability_read_phase_lookups l USING(authenticated_gateway,startup_id,request_id,phase)
 WHERE c.id=NEW.call_id AND c.request_id=NEW.request_id AND c.state='admitted' AND r.phase='ownership'
 AND json_extract(r.canonical,'$.expected_request')=json(NEW.request))
BEGIN SELECT RAISE(ABORT,'read ownership call claim mismatch'); END;
"""
for _table in ('observability_read_ownership','observability_read_phase_records','observability_read_phase_lookups'):
    _SCHEMA += f"""
CREATE TRIGGER {_table}_frozen BEFORE UPDATE ON {_table}
BEGIN SELECT RAISE(ABORT,'immutable read authority'); END;
CREATE TRIGGER {_table}_retained BEFORE DELETE ON {_table}
BEGIN SELECT RAISE(ABORT,'retained read authority'); END;
"""
MIGRATIONS = ((SCHEMA_VERSION, _SCHEMA),)
