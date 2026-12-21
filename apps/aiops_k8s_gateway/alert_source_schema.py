"""Migration 86: AlertSources revisions/proofs/receipts and Incident signal heads."""
from .gateway_db import register_migrations

SCHEMA_VERSION = 86
_SCHEMA = """
CREATE TABLE alert_sources (
 source_id TEXT PRIMARY KEY NOT NULL, current_revision INTEGER NOT NULL,
 FOREIGN KEY(source_id,current_revision) REFERENCES alert_source_revisions(source_id,auth_revision)
 DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE alert_source_revisions (
 source_id TEXT NOT NULL REFERENCES alert_sources(source_id), auth_revision INTEGER NOT NULL CHECK(auth_revision>0),
 config_json TEXT NOT NULL CHECK(json_valid(config_json)),
 credential_generation TEXT NOT NULL, credential_digest TEXT NOT NULL CHECK(length(credential_digest)=64),
 revoked INTEGER NOT NULL CHECK(revoked IN (0,1)), reason TEXT NOT NULL CHECK(length(reason)>0),
 actor_id TEXT NOT NULL REFERENCES users(id), created_at REAL NOT NULL,
 PRIMARY KEY(source_id,auth_revision)
);
CREATE TABLE alert_source_proofs (
 proof_ref TEXT PRIMARY KEY NOT NULL, source_id TEXT NOT NULL, auth_revision INTEGER NOT NULL,
 request_id TEXT NOT NULL, body_digest TEXT NOT NULL CHECK(length(body_digest)=64),
 normalized_digest TEXT NOT NULL CHECK(length(normalized_digest)=64), verified_at REAL NOT NULL,
 FOREIGN KEY(source_id,auth_revision) REFERENCES alert_source_revisions(source_id,auth_revision),
 UNIQUE(proof_ref,source_id,auth_revision)
);
ALTER TABLE alert_signals ADD COLUMN source_id TEXT REFERENCES alert_sources(source_id);
CREATE INDEX alert_signals_source ON alert_signals(source_id,fingerprint);
CREATE TABLE alert_signal_heads (
 source_id TEXT NOT NULL REFERENCES alert_sources(source_id), fingerprint TEXT NOT NULL,
 identity_json TEXT NOT NULL CHECK(json_valid(identity_json)), started_at TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('firing','recovered')),
 signal_id TEXT REFERENCES alert_signals(id), PRIMARY KEY(source_id,fingerprint)
);
CREATE TABLE alert_source_events (
 event_id TEXT PRIMARY KEY NOT NULL CHECK(length(event_id)=64), source_id TEXT NOT NULL,
 auth_revision INTEGER NOT NULL, proof_ref TEXT NOT NULL, request_id TEXT NOT NULL,
 receipt_json TEXT NOT NULL CHECK(json_valid(receipt_json)),
 FOREIGN KEY(proof_ref,source_id,auth_revision)
 REFERENCES alert_source_proofs(proof_ref,source_id,auth_revision)
);
CREATE TRIGGER alert_signal_heads_monotonic BEFORE UPDATE ON alert_signal_heads
WHEN NEW.source_id!=OLD.source_id OR NEW.fingerprint!=OLD.fingerprint OR NEW.identity_json!=OLD.identity_json
 OR NEW.started_at<OLD.started_at
 OR (NEW.started_at=OLD.started_at AND OLD.status='recovered' AND NEW.status!='recovered')
BEGIN SELECT RAISE(ABORT,'non-monotonic alert signal'); END;
"""
for _table in ("alert_source_revisions", "alert_source_proofs", "alert_source_events"):
    _SCHEMA += f"""
CREATE TRIGGER {_table}_immutable BEFORE UPDATE ON {_table}
BEGIN SELECT RAISE(ABORT,'immutable alert source fact'); END;
CREATE TRIGGER {_table}_retained BEFORE DELETE ON {_table}
BEGIN SELECT RAISE(ABORT,'retained alert source fact'); END;
"""
register_migrations(((SCHEMA_VERSION, _SCHEMA),))
