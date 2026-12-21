"""One forward migration for terminal legacy Chat source payload only.

Registration belongs to ChatSessions assembly. Historical schema owners supply
all prerequisites; this data module performs no file I/O or Handoff dispatch.
"""

MIGRATIONS = (
    (
        100,
        """
CREATE TEMP TABLE chat_retirement_sources (id TEXT PRIMARY KEY);
INSERT INTO chat_retirement_sources
SELECT s.id FROM chat_sessions s
WHERE s.engine = 'diagnosis'
  AND NOT EXISTS (SELECT 1 FROM dsh_chat_links l WHERE l.chat_id = s.id)
  AND NOT EXISTS (
    SELECT 1 FROM chat_attachments a WHERE a.session_id = s.id
      AND (a.input_id IS NOT NULL OR a.status NOT IN ('ready', 'rejected')
           OR a.parse_state NOT IN ('ready', 'rejected'))
  )
  AND NOT EXISTS (
    SELECT 1 FROM chat_messages m WHERE m.session_id = s.id
      AND (m.status != 'completed'
        OR (m.role = 'user' AND NOT EXISTS (
            SELECT 1 FROM chat_messages answer
            WHERE answer.session_id = s.id AND answer.reply_to_id = m.id AND answer.role = 'assistant'))
        OR (m.role = 'assistant' AND
        CASE WHEN json_valid(m.result_json) THEN
          COALESCE(json_type(m.result_json) != 'object'
            OR json_extract(m.result_json, '$.completion.status') != 'completed', 1)
        ELSE 1 END))
  )
  AND NOT EXISTS (
    SELECT 1 FROM chat_branch_operations b WHERE b.session_id = s.id
      AND CASE WHEN json_valid(b.response_json) THEN
        COALESCE(json_type(b.response_json) != 'object'
          OR json_extract(b.response_json, '$.id') != s.id
          OR json_type(b.response_json, '$.messages') != 'array', 1)
        ELSE 1 END
  );

-- Cross-source attachment references have SET NULL semantics. Reject them
-- explicitly so retiring one source cannot mutate another source's binding.
CREATE TEMP TABLE chat_retirement_reference_guard (ok INTEGER CHECK (ok = 1));
INSERT INTO chat_retirement_reference_guard
SELECT 0 FROM chat_attachments a JOIN chat_messages m ON m.id = a.message_id
WHERE m.session_id IN (SELECT id FROM chat_retirement_sources)
  AND a.session_id NOT IN (SELECT id FROM chat_retirement_sources)
LIMIT 1;

UPDATE chat_sessions SET current_head_id = NULL
WHERE id IN (SELECT id FROM chat_retirement_sources);
DELETE FROM chat_attachments WHERE session_id IN (SELECT id FROM chat_retirement_sources);
DELETE FROM chat_branch_operations WHERE session_id IN (SELECT id FROM chat_retirement_sources);
DELETE FROM chat_events WHERE session_id IN (SELECT id FROM chat_retirement_sources);
DELETE FROM chat_messages WHERE session_id IN (SELECT id FROM chat_retirement_sources);

UPDATE chat_session_mutations
SET response_json = (
    SELECT json_group_object(key, CASE type
        WHEN 'object' THEN json(value) WHEN 'array' THEN json(value)
        WHEN 'true' THEN json('true') WHEN 'false' THEN json('false')
        ELSE value END)
    FROM json_each(chat_session_mutations.response_json)
    WHERE key IN ('id', 'engine', 'title', 'created_at', 'updated_at', 'expires_at',
                  'message_count', 'selected_scope', 'pinned', 'archived', 'title_manual')
)
WHERE session_id IN (SELECT id FROM chat_retirement_sources)
  AND action = 'update' AND json_valid(response_json);
DROP TABLE chat_retirement_reference_guard;
DROP TABLE chat_retirement_sources;
""",
    ),
)
