"""Gateway-owned Change Request and immutable Plan Revision state."""

from __future__ import annotations

import copy
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Callable

from aiops.contracts import (
    ChangePlanningContractError,
    validate_change_planning_result,
)

from .gateway_db import GatewayDatabase
from .change_request_projection import ChangeRequestProjectionError, latest_planning_in, project_change_request_in
from . import kubernetes_change_execution_schema as _execution_schema  # noqa: F401
from .kubernetes_change_validation import (
    KubernetesChangeValidation,
    KubernetesChangeValidationError,
)
from .notification_requests import change_notification_request, persist_notification_request_in

_execution_schema.register_plan_execution_migrations()


# Preserve registration after the existing execution-schema dependencies.
from . import change_request_planning_schema as _planning_schema  # noqa: E402, F401

_CREDENTIAL = re.compile(
    r"(?is)(?:\b(?:password|passwd|token|api[_ -]?key|secret|credential)\b\s*(?::|=|\bis\b|是)\s*\S+|"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]+|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
_YAML_API_VERSION = re.compile(r"(?im)^\s*apiVersion\s*:\s*\S+")
_YAML_KIND = re.compile(r"(?im)^\s*kind\s*:\s*\S+")
_EXECUTABLE_TEXT = re.compile(
    r"(?i)(?:\b(?:kubectl|helm)\s+\S+|\b(?:bash|sh|zsh)\s+-c\b|"
    r"\b(?:curl|wget)\s+\S+[^\n]*(?:\|\s*(?:bash|sh|zsh)\b)|```(?:sh|bash)\b)"
)
_COMMAND_LINE = re.compile(
    r"(?m)^\s*(?:\$\s+|sudo\s+|env\s+)?(?:kubectl|oc|helm|docker|podman|crictl|"
    r"bash|sh|zsh|python\d*|node|ruby|perl|curl|wget|rm|cp|mv|sed|awk|jq|yq|"
    r"systemctl|service|make|ansible|terraform)\b"
)
_SHELL_SYNTAX = re.compile(r"(?m)^\s*(?:\./|/)[^\s]+|&&|\|\||\$\(|(?:^|\s)(?:\d+[<>]|>>|<<)\s*\S+")
_JSON_FENCE = re.compile(r"(?is)^\s*```json\s*(.*?)\s*```\s*$")

PhaseAccess = Callable[[str, str, str], tuple[bool, dict[str, object] | None]]


class ChangeRequestError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ChangeRequests:
    """Persists User intent and model-produced planning revisions."""

    def __init__(
        self,
        database: GatewayDatabase | Path | str,
        *,
        clock: Callable[[], float] = time.time,
        id_factory: Callable[[str], str] | None = None,
        validation: KubernetesChangeValidation | None = None,
        planning_actions_in: Callable | None = None,
    ) -> None:
        self._database = database if isinstance(database, GatewayDatabase) else GatewayDatabase(database)
        self._clock = clock
        self._id_factory = id_factory or (lambda prefix: f"{prefix}-{uuid.uuid4().hex}")
        self._validation = validation
        self._planning_actions_in = planning_actions_in

    @staticmethod
    def validate_input(action, payload, *, legacy=False):
        fields = {"submit": {"desired_outcome", "context", "idempotency_key"},
                  "input": {"content", "idempotency_key"} | (set() if legacy else {"expected_revision_id"}),
                  "retry": {"idempotency_key"}}[action]
        if not isinstance(payload, dict) or set(payload) != fields:
            raise ChangeRequestError("invalid_request", "Invalid Change Request fields")
        value = {"idempotency_key": _text(payload["idempotency_key"], "idempotency_key", 200)}
        if action == "submit":
            value.update(desired_outcome=_text(payload["desired_outcome"], "desired_outcome", 2000),
                         context=_optional_text(payload["context"], "context", 4000))
        if action == "input":
            value["content"] = _text(payload["content"], "content", 4000)
            if not legacy:
                value["expected_revision_id"] = _text(payload["expected_revision_id"], "expected_revision_id", 200)
        for name in ("desired_outcome", "context", "content"):
            if name in value:
                _reject_credentials(value[name])
                _reject_executable_proposals(value[name])
        return value

    @staticmethod
    def context_in(conn, change_request_id):
        row = conn.execute("SELECT * FROM change_requests WHERE id=?", (change_request_id,)).fetchone()
        if row is None:
            raise ChangeRequestError("not_found", "Change Request not found")
        phase = conn.execute("SELECT * FROM change_plan_phases WHERE change_request_id=? ORDER BY sequence DESC LIMIT 1",
                             (change_request_id,)).fetchone()
        revision = conn.execute("SELECT * FROM change_plan_revisions WHERE change_request_id=? AND status!='superseded' ORDER BY revision DESC LIMIT 1",
                                (change_request_id,)).fetchone()
        inputs = conn.execute("SELECT question,content FROM change_request_inputs WHERE change_request_id=? ORDER BY created_at,rowid",
                              (change_request_id,)).fetchall()
        return {**dict(row), "phase": dict(phase), "revision": dict(revision) if revision else None,
                "inputs": [dict(item) for item in inputs]}

    @staticmethod
    def find_create_in(conn, actor_id, key):
        row = conn.execute("SELECT id FROM change_requests WHERE actor_id=? AND idempotency_key=?", (actor_id,key)).fetchone()
        return ChangeRequests.context_in(conn, row[0]) if row else None

    @staticmethod
    def legacy_replay_in(conn, current, action, value, actor_id):
        if action == "submit":
            return True
        table = "change_request_inputs" if action == "input" else "change_planning_retries"
        row = conn.execute(f"SELECT * FROM {table} WHERE change_request_id=? AND idempotency_key=?",
                           (current["id"],value["idempotency_key"])).fetchone()
        if row is None:
            raise ChangeRequestError("legacy_planning_read_only", "Create a new Change Request to plan")
        if row["actor_id"] != actor_id or action == "input" and row["content"] != value["content"]:
            raise ChangeRequestError("idempotency_conflict", "Key belongs to another request")
        return True

    def reserve_planning_in(self, conn, *, current, action, value, actor_id, incident_id=None,
                            expired_retry_eligible=None):
        now = self._clock()
        if action == "submit":
            change_request_id, phase_id = self._id_factory("change-request"), self._id_factory("plan-phase")
            conn.execute("""INSERT INTO change_requests(id,incident_id,actor_id,desired_outcome,context,idempotency_key,created_at,updated_at,planning_engine)
                            VALUES(?,?,?,?,?,?,?,?,'dsh_change_plan_v1')""",
                         (change_request_id,incident_id,actor_id,value["desired_outcome"],value["context"],value["idempotency_key"],now,now))
            conn.execute("INSERT INTO change_plan_phases(id,change_request_id,sequence,status,created_at,updated_at) VALUES(?,?,1,'planning',?,?)",
                         (phase_id,change_request_id,now,now))
            _append_event(conn,change_request_id,"change_request.submitted",actor_id,{},now)
            return self.context_in(conn,change_request_id)
        phase, revision = current["phase"], current["revision"]
        if action == "input":
            if not revision or revision["id"] != value["expected_revision_id"]:
                raise ChangeRequestError("planning_conflict", "Refresh the current question")
            if phase["status"] != "needs_input" or revision["status"] != "needs_input":
                raise ChangeRequestError("input_not_expected", "No current question")
            conn.execute("""INSERT INTO change_request_inputs(id,change_request_id,actor_id,question,content,idempotency_key,created_at,question_revision_id)
                            VALUES(?,?,?,?,?,?,?,?)""", (self._id_factory("change-input"),current["id"],actor_id,revision["question"],value["content"],value["idempotency_key"],now,revision["id"]))
        else:
            expired = phase["approval_status"] == "expired" and expired_retry_eligible and expired_retry_eligible(conn,phase["id"])
            if (phase["status"] != "planning" and not expired) or (phase["approval_status"] and not expired) or any(
                    phase[key] for key in ("execution_status","orchestration_status","reconciliation_status","availability_status")):
                raise ChangeRequestError("planning_not_retryable", "Planning retry is unavailable")
            conn.execute("INSERT INTO change_planning_retries(id,change_request_id,actor_id,idempotency_key,created_at) VALUES(?,?,?,?,?)",
                         (self._id_factory("planning-retry"),current["id"],actor_id,value["idempotency_key"],now))
        conn.execute("UPDATE change_plan_phases SET status='planning',approval_status=NULL,updated_at=? WHERE id=?",(now,phase["id"]))
        self.planning_event_in(conn,current["id"],"input_received" if action=="input" else "planning_retried",actor_id,{})
        return self.context_in(conn,current["id"])

    def planning_event_in(self, conn, change_request_id, kind, actor_id, payload):
        now = self._clock()
        _append_event(conn,change_request_id,"change_request."+kind,actor_id,payload,now)
        conn.execute("UPDATE change_requests SET updated_at=? WHERE id=?",(now,change_request_id))

    def get(self, change_request_id: str) -> dict[str, object]:
        with self._database.connect() as conn:
            row = conn.execute("SELECT * FROM change_requests WHERE id = ?", (change_request_id,)).fetchone()
            if row is None:
                raise ChangeRequestError("not_found", "Change Request not found")
            try:
                return project_change_request_in(conn, row, self._validation)
            except ChangeRequestProjectionError as exc:
                raise ChangeRequestError("invalid_state", str(exc)) from exc

    def list_for_incident(self, incident_id: str) -> list[dict[str, object]]:
        with self._database.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM change_requests WHERE incident_id = ? ORDER BY created_at, id",
                (incident_id,),
            ).fetchall()
            try:
                return [project_change_request_in(conn, row, self._validation) for row in rows]
            except ChangeRequestProjectionError as exc:
                raise ChangeRequestError("invalid_state", str(exc)) from exc

    def project_for_actor(
        self,
        item: dict[str, object],
        *,
        actor_id: str,
        phase_access: PhaseAccess,
    ) -> dict[str, object]:
        projected = copy.deepcopy(item)
        status = str(projected["status"])
        visible, review = phase_access(str(projected["id"]), actor_id, status)
        if not visible:
            _redact_plan(projected)
        if self._planning_actions_in is not None:
            with self._database.connect() as conn:
                current = self.context_in(conn, str(item["id"]))
                projected["planning"]["allowed_actions"] = self._planning_actions_in(
                    conn, current=current, latest=latest_planning_in(conn, str(item["id"])), actor_id=actor_id,
                )
        if status in {"awaiting_approval", "approved", "expired"} or review is not None:
            projected["phase_review"] = review if visible else None
            if visible and review is not None:
                projected["status"] = review["status"]
                active_phase = projected.get("active_phase")
                if isinstance(active_phase, dict):
                    active_phase["status"] = review["status"]
        return projected

    def list_for_incident_for_actor(
        self, incident_id: str, *, actor_id: str, phase_access: PhaseAccess,
    ) -> list[dict[str, object]]:
        return [
            self.project_for_actor(item, actor_id=actor_id, phase_access=phase_access)
            for item in self.list_for_incident(incident_id)
        ]

    def record_validation_result_in(
        self,
        conn: sqlite3.Connection,
        command_id: str,
        result: dict[str, object],
        now: float,
    ) -> None:
        if self._validation is None:
            return
        event = self._validation.record_result_in(conn, command_id, result, now)
        if event is not None:
            change_request_id, event_type, revision_id = event
            phase_status = "awaiting_approval" if event_type == "change_request.validation_succeeded" else "planning"
            conn.execute(
                """UPDATE change_plan_phases SET status = ?, updated_at = ?
                   WHERE id = (SELECT phase_id FROM change_plan_revisions WHERE id = ?)""",
                (phase_status, now, revision_id),
            )
            conn.execute("UPDATE change_requests SET updated_at = ? WHERE id = ?", (now, change_request_id))
            _append_event(conn, change_request_id, event_type, None, {"revision_id": revision_id}, now)
            if phase_status == "awaiting_approval":
                phase = conn.execute(
                    "SELECT phase_id FROM change_plan_revisions WHERE id = ?", (revision_id,)
                ).fetchone()
                assert phase is not None
                request = change_notification_request(
                    conn, event_type="change.awaiting_approval",
                    change_request_id=change_request_id, phase_id=str(phase["phase_id"]), revision_id=revision_id, now=now,
                )
                persist_notification_request_in(conn, request, now=now)

    def publish_planning_result_in(self, conn, *, change_request_id, actor_id, raw_result,
                                   cluster_id, phase_id, base_revision_id):
        """Publish inside the authorized coordinator's transaction; never dispatch a model."""
        result = _planning_result(raw_result)
        now = self._clock()
        row = conn.execute(
            "SELECT id, status FROM change_plan_phases WHERE change_request_id = ? ORDER BY sequence DESC LIMIT 1",
            (change_request_id,),
        ).fetchone()
        if row is None:
            raise ChangeRequestError("not_found", "Change Request not found")
        if str(row["id"]) != phase_id or str(row["status"]) != "planning":
            raise ChangeRequestError("planning_conflict", "Change Request is no longer planning")
        previous = conn.execute(
            "SELECT id, revision FROM change_plan_revisions WHERE change_request_id = ? AND status != 'superseded' ORDER BY revision DESC LIMIT 1",
            (change_request_id,),
        ).fetchone()
        if (previous["id"] if previous else None) != base_revision_id:
            raise ChangeRequestError("planning_conflict", "Plan revision changed")
        revision = int(previous["revision"]) + 1 if previous is not None else 1
        if previous is not None:
            if self._validation is not None:
                self._validation.supersede_revision_in(conn, str(previous["id"]), now)
            conn.execute(
                "UPDATE change_plan_revisions SET status = 'superseded', superseded_at = ? WHERE id = ?",
                (now, previous["id"]),
            )
            _append_event(
                conn,
                change_request_id,
                "change_request.revision_superseded",
                actor_id,
                {"revision": int(previous["revision"])},
                now,
            )
        revision_id = self._id_factory("plan-revision")
        conn.execute(
            """
            INSERT INTO change_plan_revisions (
                id, change_request_id, phase_id, revision, status, question, plan_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                revision_id,
                change_request_id,
                row["id"],
                revision,
                result["status"],
                result.get("question"),
                json.dumps(result["plan"], ensure_ascii=False, sort_keys=True) if result.get("plan") else None,
                now,
            ),
        )
        conn.execute(
            "UPDATE change_plan_phases SET status = ?, updated_at = ? WHERE id = ?",
            (result["status"], now, row["id"]),
        )
        conn.execute("UPDATE change_requests SET updated_at = ? WHERE id = ?", (now, change_request_id))
        _append_event(
            conn,
            change_request_id,
            f"change_request.{result['status']}",
            None,
            {"revision": revision, "revision_id": revision_id},
            now,
        )
        if result["status"] == "validating" and self._validation is not None:
            if cluster_id is None:
                raise ChangeRequestError("invalid_plan", "Planning facts do not identify an exact Cluster")
            try:
                validation_status = self._validation.begin_in(
                    conn,
                    change_request_id=change_request_id,
                    phase_id=str(row["id"]),
                    revision_id=revision_id,
                    cluster_id=cluster_id,
                    plan=result["plan"],
                    now=now,
                )
            except KubernetesChangeValidationError as exc:
                raise ChangeRequestError(exc.code, str(exc)) from exc
            _append_event(
                conn,
                change_request_id,
                "change_request.validation_started",
                None,
                {"revision_id": revision_id, "change_count": len(result["plan"]["changes"]), "cluster_id": cluster_id},
                now,
            )
            if validation_status == "failed":
                conn.execute(
                    "UPDATE change_plan_phases SET status = 'planning', updated_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
                _append_event(
                    conn,
                    change_request_id,
                    "change_request.validation_failed",
                    None,
                    {"revision_id": revision_id},
                    now,
                )


def _planning_result(raw: dict[str, object]) -> dict[str, object]:
    try:
        return validate_change_planning_result(raw)
    except ChangePlanningContractError as exc:
        raise ChangeRequestError("invalid_plan", f"Planning response is invalid: {exc}") from exc


def _append_event(
    conn: sqlite3.Connection,
    change_request_id: str,
    event_type: str,
    actor_id: str | None,
    payload: dict[str, object],
    now: float,
) -> None:
    conn.execute(
        "INSERT INTO change_request_events (change_request_id, type, actor_id, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
        (change_request_id, event_type, actor_id, json.dumps(payload, sort_keys=True), now),
    )


def _reject_credentials(*values: str) -> None:
    if any(_CREDENTIAL.search(value) for value in values):
        raise ChangeRequestError("secure_input_required", "Sensitive values must be supplied through Secure Input")


def _reject_executable_proposals(*values: str) -> None:
    for value in values:
        if (
            (_YAML_API_VERSION.search(value) and _YAML_KIND.search(value))
            or _EXECUTABLE_TEXT.search(value)
            or _COMMAND_LINE.search(value)
            or _SHELL_SYNTAX.search(value)
        ):
            raise ChangeRequestError("executable_proposal_forbidden", "Submit the desired outcome, not an executable proposal")
        try:
            fenced = _JSON_FENCE.fullmatch(value)
            structured = json.loads(fenced.group(1) if fenced else value)
        except json.JSONDecodeError:
            continue
        if _contains_executable_proposal(structured):
            raise ChangeRequestError("executable_proposal_forbidden", "Submit the desired outcome, not executable data")


def _contains_executable_proposal(value: object) -> bool:
    if isinstance(value, dict):
        if {"apiVersion", "kind"} <= set(value) or {"op", "path"} <= set(value):
            return True
        return any(_contains_executable_proposal(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_executable_proposal(item) for item in value)
    return False


def _redact_plan(projected: dict[str, object]) -> None:
    for revision in projected.get("revisions", []):
        if isinstance(revision, dict):
            revision["plan"] = None
            revision["validation"] = None
    active = projected.get("active_revision")
    if isinstance(active, dict):
        active["plan"] = None
        active["validation"] = None


def _text(value: object, field: str, limit: int) -> str:
    normalized = value.strip() if isinstance(value, str) else ""
    if not normalized or len(normalized) > limit:
        raise ChangeRequestError("invalid_request", f"{field} is required and must not exceed {limit} characters")
    return normalized


def _optional_text(value: object, field: str, limit: int) -> str:
    normalized = value.strip() if isinstance(value, str) else ""
    if len(normalized) > limit:
        raise ChangeRequestError("invalid_request", f"{field} must not exceed {limit} characters")
    return normalized
