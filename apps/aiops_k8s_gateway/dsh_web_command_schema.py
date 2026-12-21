"""Gateway-owned Web input identities and independent cancellation receipts."""
from .gateway_db import register_migrations

register_migrations(((108, """
ALTER TABLE dsh_chat_inputs ADD COLUMN client_request_id TEXT
    CHECK (client_request_id IS NULL OR length(client_request_id) BETWEEN 1 AND 200);
ALTER TABLE dsh_chat_inputs ADD COLUMN native_message_id TEXT;
CREATE UNIQUE INDEX dsh_chat_client_request ON dsh_chat_inputs(chat_id,client_request_id)
    WHERE client_request_id IS NOT NULL;
CREATE TRIGGER dsh_chat_client_request_immutable BEFORE UPDATE OF client_request_id ON dsh_chat_inputs
WHEN NEW.client_request_id IS NOT OLD.client_request_id
BEGIN SELECT RAISE(ABORT, 'immutable client request identity'); END;
CREATE TABLE dsh_chat_cancels (
    chat_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    rpc_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    runtime_epoch TEXT NOT NULL,
    turn_start_seq INTEGER NOT NULL,
    result_json TEXT,
    error_code TEXT,
    created_at REAL NOT NULL,
    PRIMARY KEY(chat_id,rpc_id)
);
CREATE TRIGGER dsh_chat_cancel_target_immutable BEFORE UPDATE OF runtime_epoch,turn_start_seq ON dsh_chat_cancels
BEGIN SELECT RAISE(ABORT, 'immutable cancel target'); END;
"""),))
