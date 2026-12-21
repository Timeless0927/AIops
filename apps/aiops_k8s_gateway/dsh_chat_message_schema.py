"""Migration 64: target-free native Chat and immutable attachment input binding."""

from .gateway_db import register_migrations

# isort: split
from . import chat_sessions  # noqa: F401 - register prerequisites before migration 52

# isort: split
from . import chat_branch_schema  # noqa: F401 - register message-table replacement before this upgrade


register_migrations(((64, """
CREATE TABLE dsh_chat_links_new (
    chat_id TEXT PRIMARY KEY REFERENCES chat_sessions(id) ON DELETE CASCADE,
    native_id TEXT NOT NULL UNIQUE,
    deployment_target_id TEXT REFERENCES deployment_targets(id),
    binding_fingerprint TEXT CHECK (length(binding_fingerprint)=64),
    profile_digest TEXT NOT NULL CHECK (length(profile_digest)=64),
    created_at REAL NOT NULL,
    CHECK ((deployment_target_id IS NULL) = (binding_fingerprint IS NULL))
);
INSERT INTO dsh_chat_links_new SELECT * FROM dsh_chat_links;
CREATE TABLE dsh_chat_inputs_new (
    input_id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL REFERENCES dsh_chat_links_new(chat_id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash)=64),
    actor_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('start','continue','confirm_query','message')),
    admission TEXT NOT NULL CHECK (admission IN ('reserved','submitted','rejected','uncertain')),
    process_epoch TEXT NOT NULL,
    runtime_epoch TEXT,
    command_ref TEXT REFERENCES connector_commands(id),
    fact_id TEXT,
    fact_digest TEXT,
    error_code TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    model_revision TEXT,
    UNIQUE(chat_id, idempotency_key)
);
INSERT INTO dsh_chat_inputs_new SELECT * FROM dsh_chat_inputs;
DROP TABLE dsh_chat_inputs;
DROP TABLE dsh_chat_links;
ALTER TABLE dsh_chat_links_new RENAME TO dsh_chat_links;
ALTER TABLE dsh_chat_inputs_new RENAME TO dsh_chat_inputs;
CREATE INDEX dsh_chat_inputs_recent ON dsh_chat_inputs(chat_id, created_at DESC);
CREATE UNIQUE INDEX dsh_chat_input_reservation ON dsh_chat_inputs(chat_id) WHERE admission='reserved';
CREATE TABLE chat_attachments_new (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    declared_size INTEGER NOT NULL CHECK (declared_size > 0 AND declared_size <= 20971520),
    size INTEGER CHECK (size IS NULL OR (size > 0 AND size <= 20971520)),
    sha256 TEXT REFERENCES chat_attachment_blobs(sha256),
    status TEXT NOT NULL CHECK (status IN ('pending','uploading','scanning','ready','rejected','failed')),
    rejection_code TEXT,
    extracted_text TEXT,
    reserve_key TEXT NOT NULL,
    reserve_hash TEXT NOT NULL CHECK (length(reserve_hash)=64),
    message_id TEXT REFERENCES chat_messages(id) ON DELETE SET NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    parse_state TEXT NOT NULL DEFAULT 'pending',
    extracted_sha256 TEXT,
    model_use_status TEXT NOT NULL DEFAULT 'not_used',
    input_id TEXT REFERENCES dsh_chat_inputs(input_id) ON DELETE CASCADE,
    UNIQUE(owner_id,reserve_key)
);
INSERT INTO chat_attachments_new
SELECT *, NULL FROM chat_attachments;
DROP TABLE chat_attachments;
ALTER TABLE chat_attachments_new RENAME TO chat_attachments;
CREATE INDEX chat_attachments_session ON chat_attachments(owner_id,session_id,created_at,id);
CREATE INDEX chat_attachments_search ON chat_attachments(owner_id,filename);
CREATE TRIGGER chat_attachment_gc_delete AFTER DELETE ON chat_attachments
WHEN OLD.sha256 IS NOT NULL BEGIN
    INSERT OR IGNORE INTO chat_attachment_gc(sha256,queued_at) VALUES (OLD.sha256,strftime('%s','now'));
END;
CREATE TRIGGER chat_attachment_gc_replace AFTER UPDATE OF sha256 ON chat_attachments
WHEN OLD.sha256 IS NOT NULL AND OLD.sha256 <> NEW.sha256 BEGIN
    INSERT OR IGNORE INTO chat_attachment_gc(sha256,queued_at) VALUES (OLD.sha256,strftime('%s','now'));
END;
CREATE TRIGGER chat_attachment_native_binding BEFORE UPDATE OF input_id ON chat_attachments
BEGIN
    SELECT CASE WHEN NEW.input_id IS NOT NULL AND (NEW.message_id IS NOT NULL OR NOT EXISTS (
        SELECT 1 FROM dsh_chat_inputs WHERE input_id=NEW.input_id AND chat_id=NEW.session_id
    )) THEN RAISE(ABORT, 'invalid native attachment binding') END;
    SELECT CASE WHEN OLD.input_id IS NOT NULL AND NEW.input_id IS NOT OLD.input_id
        THEN RAISE(ABORT, 'immutable native attachment binding') END;
END;
"""),))

# Forward-only receipt facts; native sessions remain the history/store owner.
register_migrations(((65, """
ALTER TABLE dsh_chat_inputs ADD COLUMN image_delivery_state TEXT
    CHECK (image_delivery_state IN ('pending','complete','failed','unknown'));
ALTER TABLE dsh_chat_inputs ADD COLUMN image_delivery_error_code TEXT
    CHECK (image_delivery_error_code IS NULL OR length(image_delivery_error_code) BETWEEN 1 AND 200);
ALTER TABLE dsh_chat_inputs ADD COLUMN image_delivery_seq INTEGER
    CHECK (image_delivery_seq IS NULL OR image_delivery_seq >= 0);
"""),))

# Legacy rows stay unknown; only a new trusted input may acquire a class.
register_migrations(((79, """
ALTER TABLE dsh_chat_inputs ADD COLUMN capacity_class TEXT
    CHECK (capacity_class IN ('interactive','alert'));
ALTER TABLE dsh_chat_inputs ADD COLUMN input_profile_digest TEXT
    CHECK (input_profile_digest IS NULL OR length(input_profile_digest)=64);
CREATE TRIGGER dsh_chat_class_required BEFORE INSERT ON dsh_chat_inputs
WHEN NEW.capacity_class IS NULL OR NEW.input_profile_digest IS NULL
BEGIN SELECT RAISE(ABORT, 'missing input identity'); END;
CREATE TRIGGER dsh_chat_identity_immutable BEFORE UPDATE OF capacity_class,input_profile_digest ON dsh_chat_inputs
WHEN NEW.capacity_class IS NOT OLD.capacity_class OR NEW.input_profile_digest IS NOT OLD.input_profile_digest
BEGIN SELECT RAISE(ABORT, 'immutable input identity'); END;
"""),))
