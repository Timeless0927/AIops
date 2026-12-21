"""Gateway-owned explicit transfer from private Chat to governed Investigation."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Callable

from aiops.contracts.dsh import DshContractError, validate
from . import chat_handoff_schema  # noqa: F401
from .chat_attachments import ChatAttachments
from .dsh_chat import DshChat, DshChatError
from .gateway_db import GatewayDatabase, register_migrations
from .gateway_audit import insert_admin_audit
from .gateway_sessions import GatewaySessions
from .incident import IncidentError
from .investigation_events import append_event
from .resource_catalog import ResourceCatalog
from .resource_targets import ResourceTargets
from .user_incidents import create_user_incident_in


JSON = dict[str, object]
_SCHEMA_VERSION = 48
_SCHEMA = """
CREATE TABLE chat_handoffs (
    id TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL,
    chat_session_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
    target_type TEXT NOT NULL CHECK (target_type IN ('existing_incident', 'user_created_incident')),
    incident_id TEXT NOT NULL REFERENCES incidents(id),
    investigation_id TEXT NOT NULL REFERENCES investigations(id),
    selected_message_ids_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(actor_id, idempotency_key)
);
CREATE INDEX chat_handoffs_incident ON chat_handoffs(incident_id, created_at, id);
"""
register_migrations(((_SCHEMA_VERSION, _SCHEMA),))
register_migrations(((55, """
CREATE TABLE chat_handoff_attachments (
    handoff_id TEXT NOT NULL REFERENCES chat_handoffs(id) ON DELETE CASCADE,
    investigation_id TEXT NOT NULL REFERENCES investigations(id),
    source_attachment_id TEXT NOT NULL,
    source_message_id TEXT NOT NULL,
    sha256 TEXT NOT NULL REFERENCES chat_attachment_blobs(sha256),
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size > 0),
    extracted_sha256 TEXT,
    created_at REAL NOT NULL,
    PRIMARY KEY (handoff_id, source_attachment_id)
);
CREATE INDEX chat_handoff_attachments_investigation
    ON chat_handoff_attachments(investigation_id, created_at, source_attachment_id);
CREATE INDEX chat_handoff_attachments_blob ON chat_handoff_attachments(sha256);
"""),))


class ChatHandoffError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ChatHandoffs:
    """Commit selected Chat context as non-evidence Human Input exactly once."""

    def __init__(
        self,
        database: GatewayDatabase | Path | str,
        *,
        clock: Callable[[], float] = time.time,
        id_factory: Callable[[str], str] = lambda prefix: f"{prefix}-{uuid.uuid4().hex}",
        native_chat: DshChat | None = None,
        attachments: ChatAttachments | None = None,
    ) -> None:
        self._database = database if isinstance(database, GatewayDatabase) else GatewayDatabase(database)
        self._clock = clock
        self._id_factory = id_factory
        self._native_chat = native_chat
        self._attachments = attachments

    def authorize_scope(self, *, session, session_id, native, team_ids, selection, idempotency_key):
        """Reject unsupported authorized sources/targets before HTTP scope projection I/O."""
        key = _text(idempotency_key, "idempotency_key", 200)
        with self._database.connect() as conn:
            if native:
                if self._native_chat is None:
                    raise ChatHandoffError("runtime_unavailable", "Native Chat history is unavailable")
                self._native_chat.handoff_source_in(conn, session, session_id)
            replay = conn.execute("SELECT incident_id FROM chat_handoffs WHERE actor_id=? AND idempotency_key=?",
                                  (session.actor.actor_id, key)).fetchone()
            if replay is not None:
                _require_k8s_incident_target_in(conn, replay["incident_id"], team_ids)
            if isinstance(selection, dict):
                if isinstance(selection.get("incident_id"), str):
                    _require_k8s_incident_target_in(conn, selection["incident_id"].strip(), team_ids)
                elif isinstance(selection.get("deployment_target_id"), str):
                    _require_k8s_resource_target_in(conn, selection["deployment_target_id"].strip(), team_ids)

    def execute_native(
        self, *, session, session_id, native_selection, idempotency_key,
        target_incident_id=None, problem_summary=None, frozen_scope=None, request_id,
    ) -> JSON:
        """Copy exact completed public native events in one governed business transaction."""
        selected = _native_selection(native_selection)
        key = _text(idempotency_key, "idempotency_key", 200)
        session_id = _text(session_id, "session_id", 200)
        actor_id = session.actor.actor_id
        if self._native_chat is None:
            raise ChatHandoffError("runtime_unavailable", "Native Chat history is unavailable")
        if target_incident_id is not None:
            if problem_summary is not None or frozen_scope is not None:
                raise ChatHandoffError("invalid_handoff", "Handoff target is ambiguous")
            target_incident_id = _text(target_incident_id, "target_incident_id", 200)
            target_type, target = "existing_incident", target_incident_id
        else:
            problem_summary = _text(problem_summary, "problem_summary", 2000)
            frozen_scope = _scope(frozen_scope)
            target_type = "user_created_incident"
            target = {"problem_summary": problem_summary, "scope": frozen_scope["selection"]}
        digest = _hash({"source": "dsh", "chat_session_id": session_id,
                        "native_selection": selected, "target_type": target_type, "target": target})
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._native_chat.handoff_source_in(conn, session, session_id)
            teams = _current_teams_in(conn, session)
            replay = self._native_replay_in(conn, actor_id, key, digest, teams)
            if replay is not None:
                return replay
            if target_incident_id:
                _active_investigation(conn, target_incident_id, teams)
                target_snapshot = None
            else:
                _require_k8s_resource_target_in(conn, frozen_scope["resources"][0]["deployment_target_id"], teams)
                target_snapshot = ResourceCatalog.read_target_in(conn, frozen_scope["resources"][0]["deployment_target_id"])
                if target_snapshot is None or teams is not None and target_snapshot["team_id"] not in teams:
                    raise ChatHandoffError("chat_scope_not_found", "Chat resource scope not found")
        context = self._native_chat.resolve_handoff_selection(session, session_id, selected, request_id=request_id)
        now = self._clock()
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._native_chat.revalidate_handoff_selection_in(conn, session, session_id, context)
            teams = _current_teams_in(conn, session)
            replay = self._native_replay_in(conn, actor_id, key, digest, teams)
            if replay is not None:
                return replay
            if target_incident_id:
                investigation_id = _active_investigation(conn, target_incident_id, teams)
            else:
                if ResourceCatalog.read_target_in(conn, target_snapshot["deployment_target_id"]) != target_snapshot:
                    raise ChatHandoffError("chat_scope_changed", "Target resource binding changed")
                try:
                    target_incident_id, investigation_id = create_user_incident_in(
                        conn, problem_summary=problem_summary, resource=frozen_scope["resources"][0],
                        team_ids=teams, now=now, id_factory=self._id_factory, execution="dsh_explicit")
                except IncidentError as exc:
                    raise ChatHandoffError(exc.code, exc.message) from exc
            attachments = _native_attachments_in(conn, actor_id, session_id,
                                                [ref["input_id"] for ref in selected if ref["role"] == "user"])
            if attachments:
                if self._attachments is None:
                    raise ChatHandoffError("attachment_not_ready", "Attachment validation is unavailable")
                self._attachments.require_usable_in(conn, actor_id, session_id, [item["id"] for item in attachments])
            handoff_id = self._id_factory("handoff")
            conn.execute("""INSERT INTO chat_handoffs
                (id,actor_id,chat_session_id,idempotency_key,request_hash,target_type,
                 incident_id,investigation_id,selected_message_ids_json,created_at,native_selection_json)
                VALUES (?,?,?,?,?,?,?,?, '[]',?,?)""",
                (handoff_id, actor_id, session_id, key, digest, target_type,
                 target_incident_id, investigation_id, now, _canonical(selected)))
            for attachment in attachments:
                conn.execute("""INSERT INTO chat_handoff_attachments
                    (handoff_id,investigation_id,source_attachment_id,source_message_id,sha256,
                     filename,content_type,size,extracted_sha256,created_at,source_input_id)
                    VALUES (?,?,?,NULL,?,?,?,?,?,?,?)""",
                    (handoff_id, investigation_id, attachment["id"], attachment["sha256"], attachment["filename"],
                     attachment["content_type"], attachment["size"], attachment["extracted_sha256"], now, attachment["input_id"]))
            append_event(conn, investigation_id=investigation_id, event_type="handoff.created",
                         idempotency_key=f"handoff:{handoff_id}", actor_id=actor_id, created_at=now,
                         payload={"handoff_id": handoff_id, "chat_session_id": session_id, "target_type": target_type,
                                  "selected_native_selection": selected, "selected_message_ids": [],
                                  "selected_attachment_ids": [item["id"] for item in attachments],
                                  "material_classification": "human_input"})
            for material in context["messages"]:
                append_event(conn, investigation_id=investigation_id, event_type="human_input.assertion",
                             idempotency_key=f"handoff:{handoff_id}:native:{material['seq']}", actor_id=actor_id, created_at=now,
                             payload={"content": material["content"], "source": "chat_handoff", "handoff_id": handoff_id,
                                      "content_sha256": hashlib.sha256(material["content"].encode()).hexdigest(),
                                      "chat_session_id": session_id, "input_id": material["input_id"],
                                      "seq": material["seq"], "chat_role": material["role"],
                                      "attachments": [_attachment_material(handoff_id, item) for item in attachments
                                                      if material["role"] == "user" and item["input_id"] == material["input_id"]]})
            conn.execute("INSERT INTO chat_events (session_id,type,idempotency_key,payload_json,created_at) VALUES (?, 'handoff.completed',?,?,?)",
                         (session_id, f"handoff:{handoff_id}", _canonical({"handoff_id": handoff_id,
                          "incident_id": target_incident_id, "investigation_id": investigation_id}), now))
            conn.execute("UPDATE chat_sessions SET updated_at=? WHERE id=?", (now, session_id))
            insert_admin_audit(conn, actor_id=actor_id, target_type="investigation", target_id=investigation_id,
                               action="chat_handoff", reason="explicit_user_handoff", before=None,
                               after={"handoff_id": handoff_id, "source": "dsh", "count": len(selected)},
                               result="accepted", request_id=request_id, clock=self._clock)
            return _handoff(conn.execute("SELECT * FROM chat_handoffs WHERE id=?", (handoff_id,)).fetchone(), idempotent=False)

    @staticmethod
    def _native_replay_in(conn, actor_id, key, digest, teams):
        row = conn.execute("SELECT * FROM chat_handoffs WHERE actor_id=? AND idempotency_key=?", (actor_id, key)).fetchone()
        if row is None:
            return None
        if row["request_hash"] != digest:
            raise ChatHandoffError("idempotency_conflict", "Handoff key was used for different content")
        _require_k8s_incident_target_in(conn, row["incident_id"], teams)
        return _handoff(row, idempotent=True)


def _attachment_material(handoff_id: str, row: sqlite3.Row) -> JSON:
    return {
        "source_attachment_id": str(row["id"]),
        "retained_reference_id": f"handoff:{handoff_id}:attachment:{row['id']}",
        "filename": str(row["filename"]),
        "content_type": str(row["content_type"]),
        "size": int(row["size"]),
        "sha256": str(row["sha256"]),
        "extracted_sha256": str(row["extracted_sha256"] or ""),
    }


def _require_k8s_resource_target_in(conn, target_id, team_ids):
    row = conn.execute("SELECT resource_type FROM deployment_targets WHERE id=?", (target_id,)).fetchone()
    if row is not None and row["resource_type"] != "k8s.deployment@1":
        target = ResourceTargets.read_in(conn, target_id)
        if target is None or team_ids is not None and target["team_id"] not in team_ids:
            raise ChatHandoffError("chat_scope_not_found", "Chat resource scope not found")
        raise ChatHandoffError("resource_type_unsupported", "Handoff requires a K8s target")


def _require_k8s_incident_target_in(conn: sqlite3.Connection, incident_id: str, team_ids: set[str] | None) -> None:
    if not _incident_visible(conn, incident_id, team_ids):
        raise ChatHandoffError("handoff_target_not_found", "Handoff target not found")
    target = conn.execute("SELECT deployment_target_id FROM incidents WHERE id=?", (incident_id,)).fetchone()
    _require_k8s_resource_target_in(conn, target["deployment_target_id"], team_ids)
    link = conn.execute("SELECT d.target_snapshot_json FROM investigations i JOIN dsh_investigations d "
                        "ON d.investigation_id=i.id WHERE i.incident_id=? ORDER BY i.sequence DESC LIMIT 1",
                        (incident_id,)).fetchone()
    if link is not None and link["target_snapshot_json"]:
        _require_k8s_resource_target_in(conn, json.loads(link["target_snapshot_json"])["deployment_target_id"], team_ids)


def _active_investigation(conn: sqlite3.Connection, incident_id: str, team_ids: set[str] | None) -> str:
    _require_k8s_incident_target_in(conn, incident_id, team_ids)
    row = conn.execute(
        "SELECT id, status FROM investigations WHERE incident_id = ? ORDER BY sequence DESC LIMIT 1",
        (incident_id,),
    ).fetchone()
    if row is None:
        raise ChatHandoffError("handoff_target_not_found", "Handoff target not found")
    if row["status"] not in {"queued", "running", "paused", "human_led"}:
        raise ChatHandoffError("investigation_terminal", "Target Investigation does not accept Human Input")
    return str(row["id"])


def _incident_visible(conn: sqlite3.Connection, incident_id: str, team_ids: set[str] | None) -> bool:
    params: list[object] = [incident_id]
    scope = ""
    if team_ids is not None:
        if not team_ids:
            scope = "AND COALESCE(binding.team_id, incident.team_id) IS NULL"
        else:
            placeholders = ",".join("?" for _ in team_ids)
            scope = f"AND (COALESCE(binding.team_id, incident.team_id) IS NULL OR COALESCE(binding.team_id, incident.team_id) IN ({placeholders}))"
            params.extend(sorted(team_ids))
    return conn.execute(
        f"""SELECT 1 FROM incidents incident
            LEFT JOIN resource_bindings binding ON binding.id = incident.resource_binding_id
            WHERE incident.id = ? {scope}""",
        params,
    ).fetchone() is not None


def _scope(value: object) -> JSON:
    if not isinstance(value, dict) or set(value) != {"selection", "resources", "time_range", "revision"}:
        raise ChatHandoffError("invalid_handoff", "A frozen resource scope is required")
    resources = value.get("resources")
    if not isinstance(resources, list) or len(resources) != 1 or not isinstance(resources[0], dict):
        raise ChatHandoffError("invalid_handoff", "User-created Incident requires one Deployment Target")
    required = {
        "deployment_target_id", "cluster_id", "namespace", "service_id", "service_name",
        "workload_kind", "workload_name",
    }
    if set(resources[0]) != required or any(not isinstance(resources[0][field], str) or not resources[0][field] for field in required):
        raise ChatHandoffError("invalid_handoff", "User-created Incident resource scope is invalid")
    selection = value.get("selection")
    if not isinstance(selection, dict) or not selection:
        raise ChatHandoffError("invalid_handoff", "User-created Incident resource selection is invalid")
    return json.loads(_canonical(value))


def _text(value: object, field: str, limit: int) -> str:
    normalized = value.strip() if isinstance(value, str) else ""
    if not normalized or len(normalized) > limit:
        raise ChatHandoffError("invalid_handoff", f"{field} is required")
    return normalized


def _hash(value: JSON) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _handoff(row: sqlite3.Row, *, idempotent: bool) -> JSON:
    return {
        "id": str(row["id"]),
        "chat_session_id": str(row["chat_session_id"]),
        "target_type": str(row["target_type"]),
        "incident_id": str(row["incident_id"]),
        "investigation_id": str(row["investigation_id"]),
        "selected_message_ids": json.loads(str(row["selected_message_ids_json"])),
        "created_at": float(row["created_at"]),
        "idempotent": idempotent,
        **({"selected_native_selection": json.loads(row["native_selection_json"]), "execution_policy": "human_input_only"}
           if "native_selection_json" in row.keys() and row["native_selection_json"] is not None else {}),
    }


def _native_selection(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 20:
        raise ChatHandoffError("invalid_handoff", "Select between 1 and 20 native events")
    try:
        selected = [validate("DshHandoffSelection", value) for value in values]
    except DshContractError as exc:
        raise ChatHandoffError("invalid_handoff", "Invalid native selection") from exc
    if len({item["seq"] for item in selected}) != len(selected):
        raise ChatHandoffError("invalid_handoff", "Native event selections must be unique")
    return sorted(selected, key=lambda item: item["seq"])


def _current_teams_in(conn, session):
    actor = GatewaySessions.actor_view_in(conn, session.actor)
    if "manage_investigation" not in actor["capabilities"]:
        raise ChatHandoffError("forbidden", "manage_investigation capability is required")
    if actor["is_platform_administrator"]:
        return None
    return {row[0] for row in conn.execute("""SELECT rb.scope_id FROM role_bindings rb
        JOIN team_memberships tm ON tm.user_id=rb.user_id AND tm.team_id=rb.scope_id AND tm.active=1
        JOIN teams t ON t.id=tm.team_id AND t.active=1
        WHERE rb.user_id=? AND rb.role='sre' AND rb.active=1""", (session.actor.actor_id,))}


def _native_attachments_in(conn, actor_id, chat_id, input_ids):
    if not input_ids:
        return []
    marks = ','.join('?' for _ in input_ids)
    rows = conn.execute(f"""SELECT * FROM chat_attachments WHERE owner_id=? AND session_id=?
        AND input_id IN ({marks}) ORDER BY created_at,id""", (actor_id, chat_id, *input_ids)).fetchall()
    if any(row["status"] != "ready" or not row["sha256"] or not row["size"] or row["message_id"] is not None for row in rows):
        raise ChatHandoffError("attachment_not_ready", "Selected native attachment is not ready")
    return rows
