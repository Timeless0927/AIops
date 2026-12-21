"""Forward-only storage for User Incident manual confirmation (104)."""

MIGRATIONS = ((104, """
CREATE TABLE manual_resolutions (
    id TEXT PRIMARY KEY NOT NULL,
    incident_id TEXT NOT NULL REFERENCES incidents(id),
    actor_id TEXT NOT NULL REFERENCES users(id),
    reason TEXT NOT NULL CHECK (length(trim(reason)) BETWEEN 1 AND 2000),
    evidence_refs_json TEXT NOT NULL CHECK (json_valid(evidence_refs_json) AND json_type(evidence_refs_json)='array'),
    source_revision INTEGER NOT NULL CHECK (source_revision > 0),
    resolved_revision INTEGER NOT NULL CHECK (resolved_revision=source_revision+1),
    incident_cycle INTEGER CHECK (incident_cycle IS NULL OR incident_cycle > 0),
    idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 200),
    request_hash TEXT NOT NULL CHECK (length(request_hash)=64),
    response_json TEXT NOT NULL CHECK (json_valid(response_json)),
    created_at REAL NOT NULL,
    UNIQUE(actor_id,incident_id,idempotency_key),
    UNIQUE(incident_id,resolved_revision)
);
CREATE TRIGGER manual_resolutions_no_update BEFORE UPDATE ON manual_resolutions
BEGIN SELECT RAISE(ABORT,'manual resolution is immutable'); END;
CREATE TRIGGER manual_resolutions_no_delete BEFORE DELETE ON manual_resolutions
BEGIN SELECT RAISE(ABORT,'manual resolution is retained'); END;
CREATE TRIGGER manual_resolutions_no_replace BEFORE INSERT ON manual_resolutions
WHEN EXISTS (SELECT 1 FROM manual_resolutions WHERE id=NEW.id OR
    (actor_id=NEW.actor_id AND incident_id=NEW.incident_id AND idempotency_key=NEW.idempotency_key) OR
    (incident_id=NEW.incident_id AND resolved_revision=NEW.resolved_revision))
BEGIN SELECT RAISE(ABORT,'manual resolution is immutable'); END;
ALTER TABLE incidents ADD COLUMN manual_resolution_id TEXT REFERENCES manual_resolutions(id);
ALTER TABLE incidents ADD COLUMN resolution_revision INTEGER;
ALTER TABLE incidents ADD COLUMN resolution_cycle INTEGER;
CREATE TRIGGER incidents_manual_link_insert BEFORE INSERT ON incidents
WHEN NEW.manual_resolution_id IS NOT NULL OR NEW.resolution_revision IS NOT NULL OR NEW.resolution_cycle IS NOT NULL
BEGIN SELECT RAISE(ABORT,'manual resolution link requires existing Incident'); END;
CREATE TRIGGER incidents_manual_link_update BEFORE UPDATE OF manual_resolution_id,resolution_revision,resolution_cycle ON incidents
WHEN (NEW.manual_resolution_id IS NULL AND (NEW.resolution_revision IS NOT NULL OR NEW.resolution_cycle IS NOT NULL))
 OR (NEW.manual_resolution_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM manual_resolutions m WHERE m.id=NEW.manual_resolution_id AND m.incident_id=NEW.id
    AND m.resolved_revision=NEW.resolution_revision AND m.incident_cycle IS NEW.resolution_cycle))
 OR (OLD.manual_resolution_id IS NOT NULL AND (NEW.manual_resolution_id IS NOT OLD.manual_resolution_id
    OR NEW.resolution_revision IS NOT OLD.resolution_revision OR NEW.resolution_cycle IS NOT OLD.resolution_cycle))
BEGIN SELECT RAISE(ABORT,'invalid manual resolution link'); END;
CREATE TRIGGER incident_report_publications_no_replace BEFORE INSERT ON incident_report_publications
WHEN EXISTS (SELECT 1 FROM incident_report_publications WHERE id=NEW.id OR draft_id=NEW.draft_id
    OR (incident_id=NEW.incident_id AND version=NEW.version))
BEGIN SELECT RAISE(ABORT,'published Incident Reports are immutable'); END;
ALTER TABLE incident_report_drafts ADD COLUMN resolution_basis_json TEXT
    CHECK (resolution_basis_json IS NULL OR json_valid(resolution_basis_json));
CREATE TRIGGER incident_report_basis_frozen BEFORE UPDATE OF resolution_basis_json ON incident_report_drafts
WHEN NEW.resolution_basis_json IS NOT OLD.resolution_basis_json
BEGIN SELECT RAISE(ABORT,'Report resolution basis is immutable'); END;
CREATE TRIGGER incident_report_drafts_no_delete BEFORE DELETE ON incident_report_drafts
BEGIN SELECT RAISE(ABORT,'Report source facts are retained'); END;
CREATE TRIGGER incident_report_drafts_no_replace BEFORE INSERT ON incident_report_drafts
WHEN EXISTS (SELECT 1 FROM incident_report_drafts WHERE id=NEW.id OR
    (incident_id=NEW.incident_id AND source_revision=NEW.source_revision))
BEGIN SELECT RAISE(ABORT,'Report source facts are immutable'); END;
CREATE TRIGGER incident_report_source_frozen BEFORE UPDATE OF incident_id,source_revision,source_resolved_at,
    included_investigation_ids_json,facts_json,decision_action_history_json,evidence_references_json ON incident_report_drafts
WHEN NEW.incident_id IS NOT OLD.incident_id OR NEW.source_revision IS NOT OLD.source_revision
 OR NEW.source_resolved_at IS NOT OLD.source_resolved_at
 OR NEW.included_investigation_ids_json IS NOT OLD.included_investigation_ids_json
 OR NEW.facts_json IS NOT OLD.facts_json OR NEW.decision_action_history_json IS NOT OLD.decision_action_history_json
 OR NEW.evidence_references_json IS NOT OLD.evidence_references_json
BEGIN SELECT RAISE(ABORT,'Report source facts are immutable'); END;
"""),)
