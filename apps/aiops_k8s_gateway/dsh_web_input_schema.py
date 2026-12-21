"""Persist the safe original Web question with its Gateway-owned receipt."""
from .gateway_db import register_migrations

register_migrations(((109, """
ALTER TABLE dsh_chat_inputs ADD COLUMN client_content TEXT
    CHECK (client_content IS NULL OR length(client_content) <= 4000);
CREATE TRIGGER dsh_chat_client_content_immutable BEFORE UPDATE OF client_content ON dsh_chat_inputs
WHEN OLD.client_content IS NOT NULL AND NEW.client_content IS NOT OLD.client_content
BEGIN SELECT RAISE(ABORT, 'immutable client question'); END;
"""),))
