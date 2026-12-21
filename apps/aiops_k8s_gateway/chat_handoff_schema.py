"""Forward-only native source references; existing Handoff pins remain authoritative."""

from .gateway_db import register_migrations


register_migrations(((67, """
ALTER TABLE chat_handoffs ADD COLUMN native_selection_json TEXT;
CREATE TABLE chat_handoff_attachments_new (
    handoff_id TEXT NOT NULL REFERENCES chat_handoffs(id) ON DELETE CASCADE,
    investigation_id TEXT NOT NULL REFERENCES investigations(id),
    source_attachment_id TEXT NOT NULL,
    source_message_id TEXT,
    sha256 TEXT NOT NULL REFERENCES chat_attachment_blobs(sha256),
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size > 0),
    extracted_sha256 TEXT,
    created_at REAL NOT NULL,
    source_input_id TEXT,
    CHECK ((source_message_id IS NULL) != (source_input_id IS NULL)),
    PRIMARY KEY (handoff_id, source_attachment_id)
);
INSERT INTO chat_handoff_attachments_new SELECT *, NULL FROM chat_handoff_attachments;
DROP TABLE chat_handoff_attachments;
ALTER TABLE chat_handoff_attachments_new RENAME TO chat_handoff_attachments;
CREATE INDEX chat_handoff_attachments_investigation
    ON chat_handoff_attachments(investigation_id, created_at, source_attachment_id);
CREATE INDEX chat_handoff_attachments_blob ON chat_handoff_attachments(sha256);
"""),))
