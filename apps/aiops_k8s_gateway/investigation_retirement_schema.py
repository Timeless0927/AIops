"""One-time retirement of safe legacy request leaves; governance parents stay."""

MIGRATIONS = ((99, """
DELETE FROM diagnosis_requests
WHERE id IN (
    SELECT r.id
    FROM diagnosis_requests r
    JOIN investigations i ON i.id = r.investigation_id
    WHERE r.routing_version = 'legacy_v1'
      AND i.status IN ('completed', 'failed', 'terminated')
      AND NOT (
          COALESCE(r.outcome, '') NOT IN ('diagnosed', 'partial', 'needs_human', 'completed', 'failed')
          AND (
              r.status = 'accepted'
              OR (r.attempt_count > 0 AND (r.status != 'rejected' OR r.attempt_count > 1))
          )
      )
      AND NOT EXISTS (
          SELECT 1 FROM dsh_investigations d
          WHERE d.request_id = r.id OR d.investigation_id = r.investigation_id
      )
);
"""),)
