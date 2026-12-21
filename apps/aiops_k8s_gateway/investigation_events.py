"""Gateway-owned immutable Investigation Event history and Human Input."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Callable

from . import investigation_dispatch
from .evidence_decisions import invalidate_decisions
from .gateway_db import GatewayDatabase, register_migrations
from .investigation_event_schema import _SCHEMA, _SCHEMA_VERSION
from .notification_requests import investigation_notification_request, persist_notification_request_in


JSON = dict[str, object]
register_migrations(((_SCHEMA_VERSION, _SCHEMA),))


class InvestigationEventError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def append_event(
    conn: sqlite3.Connection,
    *,
    investigation_id: str,
    event_type: str,
    idempotency_key: str,
    payload: JSON,
    created_at: float,
    actor_id: str | None = None,
) -> JSON:
    """Append once inside the caller's transaction."""
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    content_hash = hashlib.sha256(f"{event_type}\0{actor_id or ''}\0{canonical}".encode()).hexdigest()
    existing = conn.execute(
        "SELECT * FROM investigation_events WHERE investigation_id = ? AND idempotency_key = ?",
        (investigation_id, idempotency_key),
    ).fetchone()
    if existing is not None:
        if str(existing["content_hash"]) != content_hash:
            raise InvestigationEventError("idempotency_conflict", "same request key was used for different content")
        return _event(existing)
    event_id = int(
        conn.execute(
            "SELECT COALESCE(MAX(event_id), 0) + 1 FROM investigation_events WHERE investigation_id = ?",
            (investigation_id,),
        ).fetchone()[0]
    )
    conn.execute(
        """
        INSERT INTO investigation_events (
            investigation_id, event_id, idempotency_key, event_type, actor_id,
            payload_json, content_hash, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (investigation_id, event_id, idempotency_key, event_type, actor_id, canonical, content_hash, created_at),
    )
    outcome = str(payload.get("status") or "") if event_type == "diagnosis.output" else ""
    notification_type = {
        "needs_human": "investigation.needs_input",
        "partial": "investigation.partial",
    }.get(outcome)
    if (event_type == "diagnosis.execution" and payload.get("publication") == "withheld_legacy_cutover"
            and payload.get("terminal_reconciled") is True and payload.get("execution") == "completed"):
        notification_type, outcome = "investigation.partial", "legacy_result_withheld"
    if notification_type:
        from .investigation_routing import is_dsh_investigation_in
        request = investigation_notification_request(
            conn,
            event_type=notification_type,
            investigation_id=investigation_id,
            now=created_at,
            reason=outcome,
            occurrence_key=str(event_id) if is_dsh_investigation_in(conn, investigation_id) else None,
        )
        persist_notification_request_in(conn, request, now=created_at)
    return {
        "id": event_id,
        "investigation_id": investigation_id,
        "type": event_type,
        "actor_id": actor_id,
        "payload": payload,
        "created_at": created_at,
    }


def project_latest_diagnosis_statuses(
    conn: sqlite3.Connection,
    incident_ids: list[str],
) -> dict[str, JSON]:
    """Project the latest Investigation result for Incident read models."""
    ids = sorted(set(incident_ids))
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = investigation_dispatch.latest_request_states_in(conn, ids)
    return {
        str(row["incident_id"]): {
            "diagnosis_outcome": (
                "diagnosed" if row["is_dsh"] and row["diagnosis_outcome"] == "succeeded" else row["diagnosis_outcome"]
            ),
            "evidence_gate_status": row["evidence_gate_status"],
        }
        for row in rows
    }


def effective_human_input_in(conn: sqlite3.Connection, investigation_id: str) -> JSON:
    """Freeze current assertions after corrections/retractions in this transaction."""
    snapshot = _human_input_state_in(conn, investigation_id)
    items = snapshot["items"]
    if len(items) > 100 or sum(len(item["content"].encode("utf-8")) for item in items) > 32768:
        raise InvestigationEventError("human_input_context_too_large", "Effective Human Input exceeds 32KiB or 100 items")
    return {key: snapshot[key] for key in ("event_boundary", "items")}


def revalidate_human_input_in(conn: sqlite3.Connection, investigation_id: str, snapshot: JSON) -> None:
    """Require each consumed event to remain effective; never replace frozen material."""
    if not snapshot["items"]:
        return
    try:
        current = _human_input_state_in(conn, investigation_id)
    except InvestigationEventError as exc:
        raise InvestigationEventError("human_input_changed", "Frozen Human Input cannot be verified") from exc
    active = {item["event_id"]: item for item in current["items"]}
    if (snapshot["event_boundary"] > current["event_boundary"]
            or any(item["event_id"] > snapshot["event_boundary"] or active.get(item["event_id"]) != item
                   for item in snapshot["items"])):
        raise InvestigationEventError("human_input_changed", "Consumed Human Input was corrected or retracted")


def legacy_human_inputs_in(conn: sqlite3.Connection, investigation_id: str) -> list[JSON]:
    """Keep legacy inputs unchanged while excluding native Handoff source families."""
    state = _human_input_state_in(conn, investigation_id, bounded=False)
    native_handoffs = set()
    # A pre-Handoff or module-only database has no native source references.
    if "native_selection_json" in {row[1] for row in conn.execute("PRAGMA table_info(chat_handoffs)")}:
        native_handoffs = {row[0] for row in conn.execute(
            "SELECT id FROM chat_handoffs WHERE investigation_id=? AND native_selection_json IS NOT NULL",
            (investigation_id,))}
    excluded_roots = {state["roots"][event["event_id"]] for event in state["events"]
                      if event["payload"].get("handoff_id") in native_handoffs}
    return [event for event in state["events"] if state["roots"][event["event_id"]] not in excluded_roots]


def _human_input_state_in(conn: sqlite3.Connection, investigation_id: str, *, bounded: bool = True) -> JSON:
    rows = conn.execute("""SELECT event_id,event_type,actor_id,payload_json,created_at FROM investigation_events
                           WHERE investigation_id=? AND event_type LIKE 'human_input.%'
                           ORDER BY event_id LIMIT ?""", (investigation_id, 10001 if bounded else -1)).fetchall()
    if bounded and len(rows) > 10000:
        raise InvestigationEventError("human_input_context_too_large", "Human Input history exceeds its context budget")
    roots, active, events = {}, {}, []
    for row in rows:
        event_id = row["event_id"]
        payload = json.loads(row["payload_json"])
        kind = row["event_type"].split('.', 1)[1]
        root = event_id if kind == "assertion" else roots.get(payload.get("target_event_id"))
        if root is None:
            raise InvestigationEventError("invalid_human_input", "Human Input reference is unavailable")
        roots[event_id] = root
        events.append({"event_id": event_id, "kind": kind, "actor_id": row["actor_id"],
                       "payload": payload, "created_at": float(row["created_at"])})
        if kind == "retraction":
            active.pop(root, None)
        elif kind in {"assertion", "correction"}:
            active[root] = {"event_id": event_id, "content": payload["content"],
                            "role": payload.get("chat_role", "user") if kind == "assertion" else "user"}
    items = sorted(active.values(), key=lambda item: item["event_id"])
    return {"event_boundary": rows[-1]["event_id"] if rows else 0, "items": items,
            "roots": roots, "events": events}


def transition_investigation(
    conn: sqlite3.Connection,
    *,
    investigation_id: str,
    to_status: str,
    allowed_from: set[str],
    reason: str,
    idempotency_key: str,
    created_at: float,
    actor_id: str | None = None,
) -> bool:
    row = conn.execute("SELECT status FROM investigations WHERE id = ?", (investigation_id,)).fetchone()
    if row is None or str(row["status"]) not in allowed_from:
        return False
    from_status = str(row["status"])
    conn.execute(
        "UPDATE investigations SET status = ?, updated_at = ? WHERE id = ?",
        (to_status, created_at, investigation_id),
    )
    append_event(
        conn,
        investigation_id=investigation_id,
        event_type="investigation.lifecycle",
        idempotency_key=idempotency_key,
        payload={"from": from_status, "to": to_status, "reason": reason},
        actor_id=actor_id,
        created_at=created_at,
    )
    if to_status == "failed":
        from .investigation_routing import is_dsh_investigation_in
        request = investigation_notification_request(
            conn,
            event_type="investigation.failed",
            investigation_id=investigation_id,
            now=created_at,
            reason=reason,
            occurrence_key=idempotency_key if is_dsh_investigation_in(conn, investigation_id) else None,
        )
        persist_notification_request_in(conn, request, now=created_at)
    return True


class InvestigationEvents:
    """Replays Investigation Events and appends immutable Human Input."""

    def __init__(
        self,
        database: GatewayDatabase | Path | str,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._database = database if isinstance(database, GatewayDatabase) else GatewayDatabase(database)
        self._clock = clock

    def list(self, investigation_id: str, *, after: int = 0, limit: int = 100) -> JSON:
        page, _ = self.poll(investigation_id, after=after, limit=limit)
        return page

    def poll(self, investigation_id: str, *, after: int = 0, limit: int = 100) -> tuple[JSON, str]:
        if after < 0 or not 1 <= limit <= 200:
            raise InvestigationEventError("invalid_pagination", "after and limit are outside the supported range")
        with self._database.connect() as conn:
            conn.execute("BEGIN")
            investigation = conn.execute("SELECT status FROM investigations WHERE id = ?", (investigation_id,)).fetchone()
            if investigation is None:
                raise InvestigationEventError("investigation_not_found", "Investigation was not found")
            rows = conn.execute(
                """
                SELECT * FROM investigation_events
                WHERE investigation_id = ? AND event_id > ?
                ORDER BY event_id LIMIT ?
                """,
                (investigation_id, after, limit + 1),
            ).fetchall()
        events = [_event(row) for row in rows[:limit]]
        return (
            {
                "events": events,
                "next_cursor": int(events[-1]["id"]) if events else after,
                "has_more": len(rows) > limit,
            },
            str(investigation["status"]),
        )

    def submit_human_input(
        self,
        investigation_id: str,
        *,
        kind: str,
        content: str,
        actor_id: str,
        idempotency_key: str,
        target_event_id: int | None = None,
    ) -> JSON:
        if kind not in {"assertion", "correction", "retraction"}:
            raise InvestigationEventError("invalid_human_input", "unsupported Human Input kind")
        content = content.strip()
        if not content or len(content) > 4000 or not idempotency_key.strip():
            raise InvestigationEventError("invalid_human_input", "content and idempotency_key are required")
        if (kind == "assertion") != (target_event_id is None):
            raise InvestigationEventError("invalid_human_input", "correction and retraction must target Human Input")
        payload: JSON = {"content": content}
        if target_event_id is not None:
            payload["target_event_id"] = target_event_id
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            investigation = conn.execute("SELECT status FROM investigations WHERE id = ?", (investigation_id,)).fetchone()
            if investigation is None:
                raise InvestigationEventError("investigation_not_found", "Investigation was not found")
            existing = conn.execute(
                "SELECT 1 FROM investigation_events WHERE investigation_id = ? AND idempotency_key = ?",
                (investigation_id, idempotency_key.strip()),
            ).fetchone()
            if existing is not None:
                return append_event(
                    conn,
                    investigation_id=investigation_id,
                    event_type=f"human_input.{kind}",
                    idempotency_key=idempotency_key.strip(),
                    payload=payload,
                    actor_id=actor_id,
                    created_at=self._clock(),
                )
            if kind == "assertion" and investigation["status"] in {"completed", "failed", "terminated"}:
                raise InvestigationEventError("investigation_terminal", "terminal Investigation does not accept Human Input")
            if target_event_id is not None:
                target = conn.execute(
                    "SELECT event_type FROM investigation_events WHERE investigation_id = ? AND event_id = ?",
                    (investigation_id, target_event_id),
                ).fetchone()
                if target is None or not str(target["event_type"]).startswith("human_input."):
                    raise InvestigationEventError("invalid_reference", "correction and retraction must target Human Input")
            event = append_event(
                conn,
                investigation_id=investigation_id,
                event_type=f"human_input.{kind}",
                idempotency_key=idempotency_key.strip(),
                payload=payload,
                actor_id=actor_id,
                created_at=self._clock(),
            )
            if target_event_id is not None:
                _invalidate_dependencies(conn, investigation_id, target_event_id, int(event["id"]), self._clock())
            conn.commit()
        return event

    def control(
        self,
        investigation_id: str,
        *,
        action: str,
        actor_id: str,
        idempotency_key: str,
    ) -> JSON:
        transitions = {
            "pause": ({"queued", "running"}, "paused"),
            "takeover": ({"queued", "running", "paused"}, "human_led"),
            "terminate": ({"queued", "running", "paused", "human_led"}, "terminated"),
        }
        if action not in transitions or not idempotency_key.strip():
            raise InvestigationEventError("invalid_control", "unsupported Investigation control")
        allowed_from, to_status = transitions[action]
        now = self._clock()
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM investigation_events WHERE investigation_id = ? AND idempotency_key = ?",
                (investigation_id, idempotency_key.strip()),
            ).fetchone()
            from .investigation_routing import is_dsh_investigation_in
            if is_dsh_investigation_in(conn, investigation_id):
                raise InvestigationEventError("dsh_operation_not_supported", "Use explicit analysis inputs")
            if existing is not None:
                event = _event(existing)
                if event["actor_id"] != actor_id or event["payload"].get("reason") != f"human_{action}":  # type: ignore[union-attr]
                    raise InvestigationEventError("idempotency_conflict", "same request key was used for different content")
                return event
            changed = transition_investigation(
                conn,
                investigation_id=investigation_id,
                to_status=to_status,
                allowed_from=allowed_from,
                reason=f"human_{action}",
                idempotency_key=idempotency_key.strip(),
                actor_id=actor_id,
                created_at=now,
            )
            if not changed:
                raise InvestigationEventError("invalid_transition", f"{action} is not allowed in the current state")
            row = conn.execute(
                "SELECT * FROM investigation_events WHERE investigation_id = ? AND idempotency_key = ?",
                (investigation_id, idempotency_key.strip()),
            ).fetchone()
            conn.commit()
        assert row is not None
        return _event(row)

    def incident_id(self, investigation_id: str) -> str | None:
        with self._database.connect() as conn:
            row = conn.execute("SELECT incident_id FROM investigations WHERE id = ?", (investigation_id,)).fetchone()
        return str(row["incident_id"]) if row is not None else None

def _event(row: sqlite3.Row) -> JSON:
    return {
        "id": int(row["event_id"]),
        "investigation_id": str(row["investigation_id"]),
        "type": str(row["event_type"]),
        "actor_id": row["actor_id"],
        "payload": json.loads(str(row["payload_json"])),
        "created_at": float(row["created_at"]),
    }


def _invalidate_dependencies(
    conn: sqlite3.Connection,
    investigation_id: str,
    target_event_id: int,
    trigger_event_id: int,
    created_at: float,
) -> None:
    state = _human_input_state_in(conn, investigation_id, bounded=False)
    root = state["roots"].get(target_event_id)
    affected = {event_id for event_id, source in state["roots"].items() if source == root}

    outputs = conn.execute(
        "SELECT event_id, payload_json FROM investigation_events WHERE investigation_id = ? AND event_type = 'diagnosis.output'",
        (investigation_id,),
    ).fetchall()
    for output in outputs:
        diagnosis = json.loads(str(output["payload_json"])).get("diagnosis", {})
        if not isinstance(diagnosis, dict):
            continue
        dependencies = diagnosis.get("human_input_event_ids", [])
        if not isinstance(dependencies, list) or not affected.intersection(item for item in dependencies if isinstance(item, int)):
            continue
        output_id = int(output["event_id"])
        append_event(
            conn,
            investigation_id=investigation_id,
            event_type="judgment.invalidated",
            idempotency_key=f"judgment-invalidated:{output_id}:{trigger_event_id}",
            payload={"diagnosis_event_id": output_id, "triggered_by_event_id": trigger_event_id},
            created_at=created_at,
        )
        action_ids = diagnosis.get("recommended_action_ids", [])
        if isinstance(action_ids, list):
            canonical_action_ids = [action_id for action_id in action_ids if isinstance(action_id, str) and action_id]
            invalidate_decisions(conn, investigation_id, canonical_action_ids)
            for action_id in action_ids:
                if isinstance(action_id, str) and action_id:
                    append_event(
                        conn,
                        investigation_id=investigation_id,
                        event_type="recommended_action.stale",
                        idempotency_key=f"action-stale:{action_id}:{trigger_event_id}",
                        payload={"recommended_action_id": action_id, "triggered_by_event_id": trigger_event_id},
                        created_at=created_at,
                    )
