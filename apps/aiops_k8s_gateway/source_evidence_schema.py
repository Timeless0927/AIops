"""Forward-only Source Evidence schema; no legacy proof backfill (migration 76)."""
SCHEMA_VERSION = 76

_SCHEMA = """
CREATE TABLE source_evidence_clock (
    audience TEXT PRIMARY KEY NOT NULL, time_high_water TEXT NOT NULL
);
CREATE TABLE source_evidence_sources (
    source_key TEXT PRIMARY KEY NOT NULL,
    current_proof_digest TEXT REFERENCES source_evidence_records(digest),
    proof_revision INTEGER NOT NULL DEFAULT 0 CHECK(proof_revision >= 0),
    revision_high_water INTEGER NOT NULL DEFAULT 0 CHECK(revision_high_water >= proof_revision),
    source_generation TEXT, revocation_epoch INTEGER NOT NULL DEFAULT 0 CHECK(revocation_epoch >= 0),
    ledger_epoch TEXT, revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1))
);
CREATE TABLE source_evidence_records (
    digest TEXT PRIMARY KEY NOT NULL CHECK(length(digest)=64),
    issuer_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('source_policy','source_permit','coverage')),
    evidence_id TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision >= 0),
    source_key TEXT NOT NULL REFERENCES source_evidence_sources(source_key),
    proof_digest TEXT REFERENCES source_evidence_records(digest),
    canonical BLOB NOT NULL CHECK(length(canonical)<=262144),
    binding_json TEXT NOT NULL CHECK(json_valid(binding_json)),
    imported_at TEXT NOT NULL, not_after TEXT NOT NULL,
    UNIQUE(issuer_id,kind,evidence_id,revision)
);
CREATE TABLE source_evidence_generations (
    source_key TEXT NOT NULL REFERENCES source_evidence_sources(source_key),
    generation TEXT NOT NULL, fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64),
    first_revision INTEGER NOT NULL CHECK(first_revision>0),
    PRIMARY KEY(source_key,generation)
);
CREATE TABLE source_evidence_challenges (
    challenge_digest TEXT PRIMARY KEY NOT NULL,
    registration_json TEXT NOT NULL CHECK(json_valid(registration_json)),
    expected_json TEXT NOT NULL CHECK(json_valid(expected_json)),
    request_id TEXT NOT NULL UNIQUE, startup_id TEXT NOT NULL, audience TEXT NOT NULL,
    registered_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    consumed_set_id TEXT UNIQUE REFERENCES source_evidence_sets(set_id)
);
CREATE TABLE source_evidence_sets (
    set_id TEXT PRIMARY KEY NOT NULL, challenge_digest TEXT NOT NULL UNIQUE
        REFERENCES source_evidence_challenges(challenge_digest),
    request_id TEXT NOT NULL UNIQUE, members_digest TEXT NOT NULL CHECK(length(members_digest)=64),
    imported_at TEXT NOT NULL
);
CREATE TABLE source_evidence_set_members (
    set_id TEXT NOT NULL REFERENCES source_evidence_sets(set_id),
    kind TEXT NOT NULL, source_key TEXT NOT NULL REFERENCES source_evidence_sources(source_key),
    proof_digest TEXT NOT NULL REFERENCES source_evidence_records(digest),
    evidence_digest TEXT NOT NULL REFERENCES source_evidence_records(digest),
    PRIMARY KEY(set_id,kind,source_key,proof_digest)
);
CREATE TABLE source_evidence_revocations (
    subject_digest TEXT NOT NULL, epoch INTEGER NOT NULL CHECK(epoch>0),
    subject_json TEXT NOT NULL CHECK(json_valid(subject_json)), reason TEXT NOT NULL,
    actor_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE, revoked_at TEXT NOT NULL,
    PRIMARY KEY(subject_digest,epoch)
);
CREATE TABLE source_evidence_call_links (
    call_id TEXT PRIMARY KEY NOT NULL REFERENCES tool_calls(id),
    set_id TEXT NOT NULL REFERENCES source_evidence_sets(set_id),
    linked_at TEXT NOT NULL
);
CREATE TRIGGER source_evidence_current_monotonic BEFORE UPDATE ON source_evidence_sources
WHEN NEW.revision_high_water < OLD.revision_high_water
 OR NEW.proof_revision < OLD.proof_revision OR NEW.revocation_epoch < OLD.revocation_epoch
 OR (OLD.revoked=1 AND NEW.revoked=0 AND NEW.source_generation IS OLD.source_generation)
BEGIN SELECT RAISE(ABORT,'source evidence rollback'); END;
CREATE TRIGGER source_evidence_challenge_binding BEFORE UPDATE OF challenge_digest,registration_json,
 expected_json,request_id,startup_id,audience,registered_at,expires_at ON source_evidence_challenges
BEGIN SELECT RAISE(ABORT,'immutable source challenge'); END;
CREATE TRIGGER source_evidence_challenge_consumed BEFORE UPDATE OF consumed_set_id ON source_evidence_challenges
WHEN OLD.consumed_set_id IS NOT NULL
BEGIN SELECT RAISE(ABORT,'consumed source challenge'); END;
"""
for _table in ('source_evidence_records', 'source_evidence_generations', 'source_evidence_sets',
               'source_evidence_set_members', 'source_evidence_revocations', 'source_evidence_call_links'):
    _SCHEMA += f"""
CREATE TRIGGER {_table}_frozen BEFORE UPDATE ON {_table}
BEGIN SELECT RAISE(ABORT,'immutable source evidence'); END;
"""
for _table in ('source_evidence_records', 'source_evidence_generations', 'source_evidence_sets',
               'source_evidence_set_members', 'source_evidence_revocations', 'source_evidence_call_links',
               'source_evidence_sources', 'source_evidence_clock', 'source_evidence_challenges'):
    _SCHEMA += f"""
CREATE TRIGGER {_table}_retained BEFORE DELETE ON {_table}
BEGIN SELECT RAISE(ABORT,'retained source evidence'); END;
"""
MIGRATIONS = ((SCHEMA_VERSION, _SCHEMA),)

# Gateway 80 is the predecessor; Runtime Provider migrations use another DB.
READ_SCHEMA_VERSION = 81
_READ_SCHEMA = """
CREATE TABLE source_evidence_read_receipts (
    digest TEXT PRIMARY KEY NOT NULL CHECK(length(digest)=64),
    phase TEXT NOT NULL CHECK(phase IN ('ownership','main')),
    permit_digest TEXT NOT NULL REFERENCES source_evidence_records(digest),
    canonical BLOB NOT NULL CHECK(length(canonical)<=262144),
    request_digest TEXT NOT NULL CHECK(length(request_digest)=64),
    response_digest TEXT NOT NULL CHECK(length(response_digest)=64), retained_at TEXT NOT NULL
);
CREATE TABLE source_evidence_read_acceptances (
    call_id TEXT PRIMARY KEY NOT NULL REFERENCES tool_calls(id),
    request_id TEXT UNIQUE NOT NULL,
    set_id TEXT NOT NULL REFERENCES source_evidence_sets(set_id),
    coverage_digest TEXT NOT NULL REFERENCES source_evidence_records(digest),
    evidence_digest TEXT UNIQUE NOT NULL CHECK(length(evidence_digest)=64),
    canonical BLOB NOT NULL CHECK(length(canonical)<=262144),
    submission_digest TEXT NOT NULL CHECK(length(submission_digest)=64), accepted_at TEXT NOT NULL
);
CREATE TABLE source_evidence_read_phases (
    call_id TEXT NOT NULL REFERENCES source_evidence_read_acceptances(call_id),
    phase TEXT NOT NULL CHECK(phase IN ('ownership','main')),
    receipt_digest TEXT NOT NULL REFERENCES source_evidence_read_receipts(digest),
    expected_request_json TEXT NOT NULL CHECK(json_valid(expected_request_json)),
    PRIMARY KEY(call_id,phase)
);
CREATE TRIGGER source_evidence_read_link BEFORE INSERT ON source_evidence_read_acceptances
WHEN NOT EXISTS (SELECT 1 FROM source_evidence_call_links l JOIN tool_calls c ON c.id=l.call_id
 WHERE l.call_id=NEW.call_id AND l.set_id=NEW.set_id AND c.request_id=NEW.request_id)
BEGIN SELECT RAISE(ABORT,'read evidence call mismatch'); END;
"""
for _table in ('source_evidence_read_receipts', 'source_evidence_read_acceptances', 'source_evidence_read_phases'):
    _READ_SCHEMA += f"""
CREATE TRIGGER {_table}_frozen BEFORE UPDATE ON {_table}
BEGIN SELECT RAISE(ABORT,'immutable read evidence'); END;
CREATE TRIGGER {_table}_retained BEFORE DELETE ON {_table}
BEGIN SELECT RAISE(ABORT,'retained read evidence'); END;
"""
MIGRATIONS += ((READ_SCHEMA_VERSION, _READ_SCHEMA),)

# Accepted Gateway 83 is the predecessor. S3 owns 84; S4 reserves successor 85.
PHASE_RECORD_SCHEMA_VERSION = 84
_PHASE_RECORD_SCHEMA = """
CREATE TABLE source_evidence_phase_ownership (
    call_id TEXT PRIMARY KEY NOT NULL REFERENCES tool_calls(id),
    set_id TEXT NOT NULL REFERENCES source_evidence_sets(set_id), request_id TEXT NOT NULL UNIQUE,
    request BLOB NOT NULL CHECK(length(request) BETWEEN 1 AND 65536),
    envelope BLOB NOT NULL CHECK(length(envelope) BETWEEN 1 AND 65536),
    canonical BLOB NOT NULL CHECK(length(canonical) BETWEEN 1 AND 262144),
    digest TEXT NOT NULL CHECK(length(digest)=64), retained_at TEXT NOT NULL
);
CREATE TABLE source_evidence_read_phase_records (
    authenticated_gateway TEXT NOT NULL, startup_id TEXT NOT NULL,
    request_id TEXT NOT NULL, phase TEXT NOT NULL CHECK(phase IN ('ownership','main')),
    call_id TEXT NOT NULL REFERENCES tool_calls(id),
    set_id TEXT NOT NULL REFERENCES source_evidence_sets(set_id),
    ownership_call_id TEXT REFERENCES source_evidence_phase_ownership(call_id),
    digest TEXT NOT NULL UNIQUE CHECK(length(digest)=64),
    canonical BLOB NOT NULL CHECK(length(canonical) BETWEEN 1 AND 524288),
    local_deadline REAL NOT NULL, recorded_monotonic REAL NOT NULL, expires_at TEXT NOT NULL,
    authorization_audit INTEGER NOT NULL REFERENCES admin_audit(id),
    PRIMARY KEY(authenticated_gateway,startup_id,request_id,phase),
    CHECK((phase='main' AND ownership_call_id IS NOT NULL AND ownership_call_id=call_id) OR
          (phase='ownership' AND ownership_call_id IS NULL))
);
CREATE TABLE source_evidence_phase_lookups (
    authenticated_gateway TEXT NOT NULL, startup_id TEXT NOT NULL,
    request_id TEXT NOT NULL, phase TEXT NOT NULL,
    requester TEXT NOT NULL, lookup_id TEXT NOT NULL,
    input_digest TEXT NOT NULL CHECK(length(input_digest)=64),
    outcome_digest TEXT NOT NULL CHECK(length(outcome_digest)=64), claimed_at TEXT NOT NULL,
    PRIMARY KEY(authenticated_gateway,startup_id,request_id,phase),
    UNIQUE(requester,lookup_id),
    FOREIGN KEY(authenticated_gateway,startup_id,request_id,phase)
        REFERENCES source_evidence_read_phase_records(authenticated_gateway,startup_id,request_id,phase)
);
CREATE TRIGGER source_phase_ownership_link BEFORE INSERT ON source_evidence_phase_ownership
WHEN NOT EXISTS (SELECT 1 FROM source_evidence_call_links l JOIN tool_calls c ON c.id=l.call_id
 WHERE l.call_id=NEW.call_id AND l.set_id=NEW.set_id AND c.request_id=NEW.request_id)
BEGIN SELECT RAISE(ABORT,'phase ownership call mismatch'); END;
CREATE TRIGGER source_phase_record_link BEFORE INSERT ON source_evidence_read_phase_records
WHEN NOT EXISTS (SELECT 1 FROM source_evidence_call_links l JOIN tool_calls c ON c.id=l.call_id
 WHERE l.call_id=NEW.call_id AND l.set_id=NEW.set_id AND c.request_id=NEW.request_id)
BEGIN SELECT RAISE(ABORT,'phase record call mismatch'); END;
"""
for _table in ('source_evidence_phase_ownership', 'source_evidence_read_phase_records',
               'source_evidence_phase_lookups'):
    _PHASE_RECORD_SCHEMA += f"""
CREATE TRIGGER {_table}_frozen BEFORE UPDATE ON {_table}
BEGIN SELECT RAISE(ABORT,'immutable phase record'); END;
CREATE TRIGGER {_table}_retained BEFORE DELETE ON {_table}
BEGIN SELECT RAISE(ABORT,'retained phase record'); END;
"""
MIGRATIONS += ((PHASE_RECORD_SCHEMA_VERSION, _PHASE_RECORD_SCHEMA),)
