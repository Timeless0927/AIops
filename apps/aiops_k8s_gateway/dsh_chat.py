"""Gateway-owned dsh Chat association, explicit inputs and durable receipts."""

from __future__ import annotations

import hashlib
import sqlite3
import time
import uuid
from collections.abc import Callable
from typing import Any

from aiops.contracts.dsh import MAX_MESSAGE_INPUT_BYTES, DshContractError, canonical_json, decode_cursor, encode_cursor, validate
from aiops.contracts.dsh_model_provider import MIN_CONTEXT_WINDOW_TOKENS, MAX_CONTEXT_WINDOW_TOKENS
from aiops.domain.identity import AuthSession

from .chat_content_safety import redact
from .chat_attachments import ChatAttachmentError, ChatAttachments
from .chat_sessions import ChatError, ChatSessions
from .dsh_image_readability import withheld_sequences_in
from .dsh_runtime_client import DshRuntimeClient, DshRuntimeError
from .gateway_audit import insert_admin_audit
from .gateway_db import GatewayDatabase, token_hash
from .gateway_sessions import GatewaySessions
from .identity_administration import IdentityAdministration
from .resource_authorization import AuthorizedReadScope, ResourceAuthorization, ResourceReadError
from .resource_reads import ResourceReads
from .resource_targets import ResourceTargets
from .tool_access import ToolAccess, ToolAccessError, ToolContext, ToolPrincipal


class DshChatError(ValueError):
    def __init__(self, code: str, message: str, *, submission: dict | None = None) -> None:
        super().__init__(message)
        self.code, self.submission = code, submission


class DshChat:
    def __init__(
        self, database: GatewayDatabase, chats: ChatSessions, reads: ResourceReads,
        runtime: DshRuntimeClient | None, admit_profile: Callable[[], str], *,
        authorization: ResourceAuthorization,
        process_epoch: str, model_status: Callable[[str], dict] | None = None, clock: Callable[[], float] = time.time,
        id_factory: Callable[[], str] = lambda: uuid.uuid4().hex,
        attachments: ChatAttachments | None = None,
        tool_access: ToolAccess | None = None,
    ) -> None:
        from . import dsh_chat_message_schema  # noqa: F401 - ChatSessions registers its prerequisite schema
        from .dsh_chat_schema import register_fact_observation_migration
        register_fact_observation_migration()
        from . import dsh_web_command_schema, dsh_web_input_schema  # noqa: F401 - receipt identity migration
        self._database, self._chats, self._reads = database, chats, reads
        self._authorization = authorization
        self._runtime, self._admit_profile = runtime, admit_profile
        self._process_epoch, self._clock, self._id_factory = process_epoch, clock, id_factory
        self._model_status = model_status
        self._attachments = attachments
        self._tool_access = tool_access

    def submit_input(
        self, session: AuthSession, chat_id: str, payload: object, *, request_id: str,
        client_request_id: str | None = None, client_request_hash: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        try:
            value = validate("DshInput", payload)
        except DshContractError as exc:
            raise DshChatError("invalid_request", "Invalid analysis input") from exc
        message = value["action"] == "message"
        if message:
            value = {**value, "attachment_ids": value.get("attachment_ids", [])}
        link, latest = self._load(session, chat_id)
        target_id = value.get("deployment_target_id") if value["action"] == "start" else (link or {}).get("deployment_target_id")
        if target_id is None and not message:
            raise DshChatError("not_found", "Analysis not found")
        scope = self._authorization.authorize_resource_read(session, target_id, request_id=request_id) if target_id else None
        self._binding(link, scope)
        k8s = scope is not None and scope.resource_type_revision == "k8s.deployment@1"
        if scope is not None and not k8s and ("query_type" in value or value["action"] == "confirm_query"):
            self._authorization.audit_denial(session, target_id, request_id, "invalid_request")
            raise DshChatError("invalid_request", "This resource type does not support explicit queries")
        request_hash = hashlib.sha256(canonical_json({"capacity_class": "interactive", "input": value})).hexdigest()
        if client_request_id is not None:
            if not message or not client_request_hash:
                raise DshChatError("invalid_request", "Client identity requires a Chat message")
            request_hash = client_request_hash
        existing = self._existing(session, chat_id, value["idempotency_key"], request_hash)
        if existing is not None:
            return existing, False
        with self._database.connect() as conn:
            self._require_attachment_context_in(conn, session.actor.actor_id, chat_id)
        runtime = self._require_runtime()
        health = runtime.health()
        self._profile(health, link)
        with self._database.connect() as conn:
            requires_images = conn.execute("SELECT 1 FROM chat_attachments WHERE session_id=? AND owner_id=? "
                "AND input_id IS NOT NULL AND content_type LIKE 'image/%' LIMIT 1", (chat_id, session.actor.actor_id)).fetchone() is not None
        new_images = message and bool(value["attachment_ids"]) and self._attachments is not None and self._attachments.contains_image(
            session.actor.actor_id, chat_id, value["attachment_ids"])
        requires_images = requires_images or new_images
        model_revision, context_window = self._ready_model(request_id, health, images=requires_images)
        first = value["action"] == "start" or message and link is None
        if message and link is None and value["expected_cursor"] is not None:
            raise DshChatError("stale_cursor", "The first message requires an empty cursor")
        if link is not None and value["action"] != "start":
            native = self._delivery_state(runtime.view(link["native_id"], runtime_epoch=health["runtime_epoch"]), latest)
            first = message and native["execution"] == "not_started" and value["expected_cursor"] is None
            if not first:
                self._continuable(value, native, link["native_id"], health["runtime_epoch"])
        input_id = self._id_factory()
        frozen_native_id = link["native_id"] if link is not None else self._id_factory()
        principal = ToolPrincipal("user", session.actor.actor_id, token_hash(session.token))
        preparation = self._tool_access.prepare_grant(principal=principal, scope=scope,
            context=ToolContext("chat", chat_id, frozen_native_id, principal.actor_id,
                                scope.deployment_target_id, scope.binding_fingerprint),
            issuing_input_id=input_id, request_id=request_id) if self._tool_access is not None and scope is not None else None
        grant = collision_error = None
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._owned_in(conn, session, chat_id)
            scope = self._authorization.revalidate_in(conn, scope) if scope else None
            current = conn.execute("SELECT * FROM dsh_chat_links WHERE chat_id=?", (chat_id,)).fetchone()
            self._binding(dict(current) if current else None, scope)
            duplicate = self._existing_in(conn, chat_id, value["idempotency_key"], request_hash)
            if duplicate is not None:
                return duplicate, False
            self._require_attachment_context_in(conn, session.actor.actor_id, chat_id)
            if conn.execute("SELECT 1 FROM dsh_chat_inputs WHERE chat_id=? AND admission='reserved'", (chat_id,)).fetchone():
                raise DshChatError("input_in_progress", "An analysis input is in progress")
            if value["action"] == "start" and conn.execute(
                "SELECT 1 FROM dsh_chat_inputs WHERE chat_id=? AND admission IN ('submitted','uncertain')", (chat_id,),
            ).fetchone():
                raise DshChatError("input_in_progress", "Analysis already started; read its state before continuing")
            if client_request_id is not None and conn.execute("SELECT 1 FROM dsh_chat_inputs WHERE chat_id=? "
                    "AND admission='uncertain'", (chat_id,)).fetchone():
                raise DshChatError("input_in_progress", "An input remains unconfirmed")
            if current is None:
                if not first:
                    raise DshChatError("not_found", "Analysis not found")
                native_id = frozen_native_id
                conn.execute(
                    "INSERT INTO dsh_chat_links VALUES (?,?,?,?,?,?)",
                    (chat_id, native_id, scope.deployment_target_id if scope else None, scope.binding_fingerprint if scope else None,
                     health["profile_digest"], self._clock()),
                )
                link = {"native_id": native_id, "profile_digest": health["profile_digest"]}
            else:
                link = dict(current)
                if link["profile_digest"] != health["profile_digest"]:
                    raise DshChatError("profile_mismatch", "The Chat profile no longer matches")
            now = self._clock()
            conn.execute(
                """INSERT INTO dsh_chat_inputs
                   (input_id,chat_id,idempotency_key,request_hash,actor_id,action,admission,
                    process_epoch,runtime_epoch,created_at,updated_at,model_revision,capacity_class,input_profile_digest,client_request_id)
                   VALUES (?,?,?,?,?,?,'reserved',?,?,?,?,?,'interactive',?,?)""",
                (input_id, chat_id, value["idempotency_key"], request_hash, session.actor.actor_id,
                 value["action"], self._process_epoch, health["runtime_epoch"], now, now, model_revision, health["profile_digest"], client_request_id),
            )
            wire = {"operation_id": input_id, "action": "start" if first else "continue",
                    "capacity_class": "interactive",
                    "content": redact(value["content"]), "facts": [], "expected_cursor": value.get("expected_cursor"),
                    "runtime_epoch": health["runtime_epoch"], "profile_digest": health["profile_digest"], "model_revision": model_revision}
            if client_request_id is not None:
                if len(wire["content"]) > 4000:
                    raise DshChatError("invalid_request", "Invalid analysis input")
                wire["client_request_id"] = client_request_id
                conn.execute("UPDATE dsh_chat_inputs SET client_content=? WHERE input_id=?", (wire["content"], input_id))
            if message:
                ids = value["attachment_ids"]
                if ids and self._attachments is None:
                    raise ChatAttachmentError("attachment_unavailable", "附件服务不可用")
                wire.update(purpose="chat", attachments=self._attachments.native_inputs_in(
                    conn, session.actor.actor_id, chat_id, input_id, ids,
                    image_input_supported=new_images) if ids else [])
                requires_images = requires_images or any(item["kind"] == "image" for item in wire["attachments"])
                if requires_images:
                    conn.execute("UPDATE dsh_chat_inputs SET image_delivery_state='pending' WHERE input_id=?", (input_id,))
                if len(canonical_json(wire)) > MAX_MESSAGE_INPUT_BYTES:
                    raise DshChatError("native_input_too_large", "发送内容编码后超过 8MiB，请减少附件内容")
                validate("DshRuntimeInput", wire)
            self._audit_in(conn, scope or session.actor, input_id, request_id, "reserved")
            if preparation is not None:
                try:
                    grant = self._tool_access.issue_grant_in(conn, preparation.phase_check,
                        principal=principal, scope=scope,
                        context_kind="chat", context_id=chat_id, native_id=link["native_id"], issuing_input_id=input_id,
                        preparation=preparation, request_id=request_id,
                        runtime_input=wire, session_limit=context_window * 7 // 4)
                except ToolAccessError as exc:
                    if exc.code != "tool_set_too_large" or str(exc.__cause__) != "tool_name_collision":
                        raise
                    receipt = self._finish_in(conn, input_id, "rejected", exc.code, scope or session.actor, request_id)
                    collision_error = DshChatError(exc.code, str(exc), submission=receipt)
        if collision_error is not None:
            raise collision_error
        dispatched = False
        try:
            facts = []
            if k8s and value["action"] in {"start", "confirm_query"}:
                fact = self._reads.read_deployment_status(
                    scope, input_id,
                    record_command_in=lambda conn, command: self._record_command_in(conn, session, chat_id, input_id, command),
                )
                try:
                    validate("DshReadFact", fact)
                except DshContractError as exc:
                    raise DshChatError("invalid_output", "K8s query requires one valid Gateway fact") from exc
                facts.append(fact)
                with self._database.connect() as conn:
                    conn.execute(
                        "UPDATE dsh_chat_inputs SET fact_id=?,fact_digest=?,fact_observed_at=? WHERE input_id=?",
                        (fact["fact_id"], hashlib.sha256(canonical_json(fact)).hexdigest(), fact["observed_at"], input_id),
                    )
            self._profile(health, link)
            if self._ready_model(request_id, health, images=requires_images) != (model_revision, context_window):
                raise DshChatError("model_revision_mismatch", "Model configuration changed before dispatch")
            with self._database.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                self._owned_in(conn, session, chat_id)
                scope = self._authorization.revalidate_in(conn, scope) if scope else None
                self._require_attachment_context_in(conn, session.actor.actor_id, chat_id)
                if message and self._attachments is not None:
                    self._attachments.native_delivery_in(conn, session.actor.actor_id, chat_id, input_id, value["attachment_ids"])
                self._audit_in(conn, scope or session.actor, input_id, request_id, "dispatch_authorized")
            wire["facts"] = facts
            if first and scope is not None and scope.resource_type_revision == "k8s.deployment@1" and len(facts) != 1:
                raise DshChatError("invalid_output", "K8s start requires exactly one Gateway fact")
            accepted = (runtime.submit(link["native_id"], wire, tool_grant=grant) if grant is not None
                        else runtime.submit(link["native_id"], wire))
            dispatched = True
            if any(accepted.get(key) != expected for key, expected in (
                    ("model_revision", model_revision), ("operation_id", input_id), ("native_id", link["native_id"]),
                    ("runtime_epoch", health["runtime_epoch"]), ("capacity_class", "interactive"), ("accepted", True))):
                raise DshRuntimeError("invalid_runtime_response", "Invalid accepted model revision", uncertain=True)
            if client_request_id is not None and not accepted.get("message_id"):
                raise DshRuntimeError("invalid_runtime_response", "Missing native message identity", uncertain=True)
            with self._database.connect() as conn:
                self._owned_in(conn, session, chat_id)
                if client_request_id is not None:
                    conn.execute("UPDATE dsh_chat_inputs SET native_message_id=? WHERE input_id=?", (accepted["message_id"], input_id))
                conn.execute("UPDATE dsh_chat_inputs SET model_revision=? WHERE input_id=?",
                             (accepted["model_revision"], input_id))
                if message and self._attachments is not None:
                    self._attachments.native_delivery_in(conn, session.actor.actor_id, chat_id, input_id, value["attachment_ids"], included=True)
        except (ResourceReadError, DshRuntimeError, DshChatError, ChatAttachmentError) as exc:
            uncertain = isinstance(exc, DshRuntimeError) and exc.uncertain
            receipt = self._finish(input_id, "uncertain" if uncertain else "rejected", exc.code, scope or session.actor, request_id,
                                   rejected_capability=grant["capability"] if grant and not uncertain and not dispatched else None)
            raise DshChatError(
                "dispatch_uncertain" if uncertain else exc.code, str(exc),
                submission=None if exc.code in {"not_found", "unauthorized"} else receipt,
            ) from exc
        except Exception as exc:
            receipt = self._finish(input_id, "uncertain", "dispatch_uncertain", scope or session.actor, request_id)
            raise DshChatError("dispatch_uncertain", "Input outcome is unknown; refresh state before continuing", submission=receipt) from exc
        return self._finish(input_id, "submitted", None, scope or session.actor, request_id), True

    def native_chat(self, session, native_id, *, request_id):
        with self._database.connect() as conn:
            row = conn.execute("SELECT chat_id FROM dsh_chat_links WHERE native_id=?", (native_id,)).fetchone()
            if row is None:
                raise DshChatError("not_found", "Chat not found")
            self._owned_in(conn, session, row["chat_id"])
        self.readable_native(session, row["chat_id"], request_id=request_id)
        return row["chat_id"]

    def client_submission(self, session, chat_id, client_id, digest, *, request_id):
        link, _ = self._load(session, chat_id)
        scope = self._authorized_link(session, chat_id, link, request_id)
        with self._database.connect() as conn:
            row = conn.execute("SELECT * FROM dsh_chat_inputs WHERE chat_id=? AND client_request_id=?", (chat_id, client_id)).fetchone()
        if row is None:
            return None
        if row["request_hash"] != digest:
            raise DshChatError("idempotency_conflict", "Input conflicts with its original request")
        if row["admission"] in {"reserved", "uncertain"}:
            runtime = self._require_runtime()
            native = runtime.view(link["native_id"], runtime_epoch=runtime.health(require_ready=False)["runtime_epoch"])
            proved = native.get("input_seq", -1) >= 0 and native.get("message_id") and native.get("client_request_id") == client_id and all(
                native.get(key) == row[field] for key, field in (("input_operation_id", "input_id"),
                ("model_revision", "model_revision"), ("input_runtime_epoch", "runtime_epoch"),
                ("input_profile_digest", "input_profile_digest"), ("capacity_class", "capacity_class")))
            self._check_delivery(session, chat_id, scope)
            if proved:
                with self._database.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    self._owned_in(conn, session, chat_id)
                    if scope:
                        self._authorization.revalidate_in(conn, scope)
                    conn.execute("UPDATE dsh_chat_inputs SET admission='submitted',native_message_id=?,error_code=NULL,updated_at=? WHERE input_id=?",
                                 (native["message_id"], self._clock(), row["input_id"]))
                    self._audit_in(conn, scope or session.actor, row["input_id"], request_id, "reconciled")
                    row = conn.execute("SELECT * FROM dsh_chat_inputs WHERE input_id=?", (row["input_id"],)).fetchone()
        self._check_delivery(session, chat_id, scope)
        return self._receipt(row)

    def image_delivery(self, session: AuthSession, chat_id: str, input_id: str, *, request_id: str) -> dict:
        """Read one durable image receipt without reconciling or reading native content."""
        with self._database.connect() as conn:
            conn.execute("BEGIN")
            self._owned_in(conn, session, chat_id)
            link = conn.execute("SELECT * FROM dsh_chat_links WHERE chat_id=?", (chat_id,)).fetchone()
            scope = self._authorization.authorize_resource_read_in(conn, session, link["deployment_target_id"]) if link and link["deployment_target_id"] else None
            self._binding(link, scope)
            self._require_attachment_context_in(conn, session.actor.actor_id, chat_id)
            row = conn.execute(
                "SELECT input_id,image_delivery_state,image_delivery_error_code FROM dsh_chat_inputs "
                "WHERE chat_id=? AND input_id=? AND image_delivery_state IS NOT NULL", (chat_id, input_id),
            ).fetchone()
            if row is None:
                raise DshChatError("not_found", "Input not found")
            return validate("DshImageDeliveryResponse", {"input_id": row["input_id"], "image_delivery": {
                "state": row["image_delivery_state"], "error_code": row["image_delivery_error_code"],
            }})

    def pending_inputs(self, session, chat_id, *, request_id):
        link, _ = self._load(session, chat_id)
        scope = self._authorized_link(session, chat_id, link, request_id)
        with self._database.connect() as conn:
            rows = conn.execute("SELECT * FROM dsh_chat_inputs WHERE chat_id=? AND client_request_id IS NOT NULL "
                                "AND admission IN ('reserved','uncertain') ORDER BY created_at,input_id LIMIT 100", (chat_id,)).fetchall()
        items = []
        for row in rows:
            try:
                receipt = self.client_submission(session, chat_id, row["client_request_id"], row["request_hash"], request_id=request_id)
            except DshRuntimeError:
                receipt = self._receipt(row)
            if receipt["admission"] in {"reserved", "uncertain"}:
                items.append({"request_id": row["client_request_id"], "content": row["client_content"],
                              "created_at": row["created_at"], "state": "uncertain"})
        self._check_delivery(session, chat_id, scope)
        return validate("DshPendingInputs", {"items": items})

    def _require_attachment_context_in(self, conn, owner_id, chat_id):
        if self._attachments is not None:
            self._attachments.require_usable_in(conn, owner_id, chat_id)
        elif conn.execute("SELECT 1 FROM chat_attachments WHERE owner_id=? AND session_id=? AND input_id IS NOT NULL",
                          (owner_id, chat_id)).fetchone():
            raise ChatAttachmentError("attachment_unavailable", "附件服务不可用")

    def facts(self, session: AuthSession, chat_id: str, *, fact_ids: list[str], request_id: str,
              view: str, input_operation_id: str | None) -> dict:
        with self._database.connect() as conn:
            conn.execute("BEGIN")
            self._owned_in(conn, session, chat_id)
            link = conn.execute("SELECT * FROM dsh_chat_links WHERE chat_id=?", (chat_id,)).fetchone()
            if view not in {"input", "history"} or (view == "input") != (input_operation_id is not None):
                raise DshContractError("Invalid fact view")
            if input_operation_id is not None:
                row = conn.execute("SELECT input_id FROM dsh_chat_inputs WHERE chat_id=? AND input_id=?",
                                   (chat_id, input_operation_id)).fetchone()
                if row is None:
                    raise DshChatError("not_found", "Input not found")
            if link is None or link["deployment_target_id"] is None or self._tool_access is None:
                return {"facts": [], "fact_context": {"input_operation_id": input_operation_id, "references": []}}
            context = ToolContext("chat", chat_id, link["native_id"], session.actor.actor_id,
                                  link["deployment_target_id"], link["binding_fingerprint"])
            principal = ToolPrincipal("user", session.actor.actor_id, token_hash(session.token))
            selected = self._tool_access.historical_facts_in(conn, context=context, fact_ids=fact_ids,
                principal=principal, reference_input_id=input_operation_id)
            if view == "input":
                selected["facts"] = self._tool_access.accepted_facts_in(conn, context=context, fact_ids=fact_ids,
                    principal=principal, input_operation_id=input_operation_id)
            ids = {item["fact"]["fact_id"] for item in selected["facts"]}
            selected["fact_context"]["references"] = [ref for ref in selected["fact_context"]["references"]
                                                       if ref["fact_id"] in ids]
            return selected

    def analysis(self, session: AuthSession, chat_id: str, *, request_id: str) -> dict[str, Any]:
        link, latest = self._load(session, chat_id)
        if link is None:
            return {"chat_session_id": chat_id, "engine": "dsh", "execution": "not_started", "cursor": None, "profile_digest": None, "resource_target": None, "model_revision": None, "evidence_budget": None, "incomplete_reason": None}
        scope = self._authorized_link(session, chat_id, link, request_id)
        runtime = self._require_runtime()
        health = runtime.health(require_ready=False)
        raw_native = runtime.view(link["native_id"], runtime_epoch=health["runtime_epoch"])
        latest = self._record_delivery(session, chat_id, link, latest, raw_native, request_id)
        native = self._delivery_state(raw_native, latest)
        self._check_delivery(session, chat_id, scope)
        with self._database.connect() as conn:
            conn.execute("BEGIN")
            if scope:
                self._authorization.revalidate_in(conn, scope)
            resource_target = ResourceTargets.view_in(conn, scope.deployment_target_id) if scope else None
            budget = self._tool_access.budget_state_in(conn, context_kind="chat", context_id=chat_id) if self._tool_access else None
        output = {"chat_session_id": chat_id, "engine": "dsh", "execution": native["execution"],
                  "cursor": native["cursor"], "profile_digest": native["profile_digest"],
                  "model_revision": native["model_revision"], "resource_target": resource_target,
                  "evidence_budget": {key: budget[key] for key in ("state", "calls_used", "max_calls")} if budget else None,
                  "incomplete_reason": (budget["state"] if budget and budget["state"] != "available" else
                      {"blocked": "turn_blocked", "context_window_exceeded": "context_window_exceeded",
                       **{code: code for code in ('model_request_timeout', 'native_timeout',
                           'step_budget_exhausted', 'turn_budget_exhausted', 'budget_exhausted',
                           'session_budget_exhausted', 'grant_expired')},
                       "max_tokens": "max_tokens"}.get(native.get("stop_reason")) if native["execution"] == "failed" else None)}
        if latest is not None:
            output["latest_submission"] = self._receipt(latest)
        if "result" in native:
            associated = latest is not None and latest["admission"] in {"submitted", "uncertain", "reserved"} and all(native.get(key) == latest[field] for key, field in (
                ("input_operation_id", "input_id"), ("model_revision", "model_revision"),
                ("input_runtime_epoch", "runtime_epoch"), ("input_profile_digest", "input_profile_digest"),
                ("capacity_class", "capacity_class"))) and latest["capacity_class"] is not None and (
                    native.get("input_seq", -1) >= 0 and native.get("turn_start_seq", -1) >= 0
                    and native.get("turn_end_seq", -1) > max(native["input_seq"], native["turn_start_seq"]))
            context = self._fact_refs(session, chat_id, link, native["result"]["fact_refs"],
                                      latest["input_id"] if associated else None)
            output["result"] = {"text": redact(native["result"]["text"]),
                "fact_refs": [ref["fact_id"] for ref in context["references"]], "fact_context": context}
        return validate("DshAnalysisView", output)

    def _native_read_context(self, session, chat_id, request_id, *, runtime_epoch=None):
        link, latest = self._load(session, chat_id)
        scope = self._authorized_link(session, chat_id, link, request_id)
        runtime = self._require_runtime()
        if runtime_epoch is None:
            runtime_epoch = runtime.health(require_ready=False)['runtime_epoch']
        if latest and latest.get("image_delivery_state") in {"pending", "unknown"}:
            self._record_delivery(session, chat_id, link, latest,
                                  runtime.view(link["native_id"], runtime_epoch=runtime_epoch), request_id)
        self._check_delivery(session, chat_id, scope)
        return link, latest, scope, runtime, runtime_epoch

    def readable_native(self, session: AuthSession, chat_id: str, *, request_id: str, runtime_epoch: str | None = None) -> dict:
        """Authorize the native read using the same current gate as history.

        Withheld answers require an exact durable turn-end sequence. Unknown
        associations still refuse the whole read instead of guessing a turn.
        """
        link, _, scope, _, _ = self._native_read_context(session, chat_id, request_id, runtime_epoch=runtime_epoch)
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._owned_in(conn, session, chat_id)
            if scope:
                self._authorization.revalidate_in(conn, scope)
            self._require_attachment_context_in(conn, session.actor.actor_id, chat_id)
            withheld = withheld_sequences_in(conn, chat_id)
        if withheld is None:
            raise DshChatError("delivery_withheld", "Native web read requires an associated delivery boundary")
        return {"native_id": link["native_id"], "withheld": withheld}

    def history(
        self, session: AuthSession, chat_id: str, *, request_id: str,
        after: str | None = None, limit: int = 50,
    ) -> dict[str, Any]:
        link, latest, scope, runtime, runtime_epoch = self._native_read_context(session, chat_id, request_id)
        value = runtime.history(link["native_id"], runtime_epoch=runtime_epoch, after=after, limit=limit)
        self._check_delivery(session, chat_id, scope)
        events = []
        for event in value["events"]:
            proof = event.get("handoff_proof")
            event = {key: value for key, value in event.items() if key not in {"handoff_proof", "handoff"}}
            display = dict(event["display"])
            known = None
            if "input_id" in display:
                with self._database.connect() as conn:
                    # Forward migration 65 is nullable and may be applying
                    # while old text rows are still being read.
                    known = conn.execute("SELECT * FROM dsh_chat_inputs WHERE chat_id=? AND input_id=?", (chat_id, display["input_id"])).fetchone()
                if known is None:
                    display.pop("input_id", None)
                    display.pop("text", None)
                elif "image_delivery_state" in known.keys() and known["image_delivery_state"] is not None and known["image_delivery_state"] != "complete" and event["type"] == "answer":
                    event = {**event, "type": "status"}
                    display.pop("text", None)
                    display["summary"] = "图片投递未获完整确认，本轮没有可用分析答案"
            for key in ("text", "summary", "tool_name"):
                if key in display:
                    display[key] = redact(display[key])
            proved_input = (proof and known is not None and known["admission"] == "submitted"
                    and known["actor_id"] == session.actor.actor_id
                    and known["image_delivery_state"] in {None, "complete"}
                    and known["model_revision"] == proof["model_revision"]
                    and known["input_id"] == proof["input_id"] == display.get("input_id")
                    and proof["turn_start_seq"] < proof["input_seq"] < proof["turn_end_seq"]
                    and display.get("text") and event["type"] in {"input", "answer"}
                    and (event["seq"] == proof["input_seq"] if event["type"] == "input"
                         else proof["input_seq"] < event["seq"] < proof["turn_end_seq"]))
            if "fact_refs" in display:
                context = self._fact_refs(session, chat_id, link, display["fact_refs"],
                                          known["input_id"] if proved_input else None)
                display["fact_refs"] = [ref["fact_id"] for ref in context["references"]]
                event["fact_context"] = context
            if proved_input:
                event["handoff"] = {"input_id": proof["input_id"], "seq": event["seq"],
                                    "role": "user" if event["type"] == "input" else "assistant"}
            events.append({**event, "display": display})
        return validate("DshHistoryPage", {"chat_session_id": chat_id, "events": events,
                                          "next_cursor": value["next_cursor"], "has_more": value["has_more"]})

    def handoff_source_in(self, conn, session, chat_id):
        """Current source authorization, including replay; never reads native or resources."""
        self._owned_in(conn, session, chat_id)
        row = conn.execute("SELECT * FROM dsh_chat_links WHERE chat_id=?", (chat_id,)).fetchone()
        if row is None:
            raise DshChatError("not_found", "Analysis not found")
        link = dict(row)
        scope = (self._authorization.authorize_resource_read_in(conn, session, link["deployment_target_id"])
                 if link["deployment_target_id"] else None)
        self._binding(link, scope)
        if scope is not None and scope.resource_type_revision != "k8s.deployment@1":
            raise DshChatError("resource_type_unsupported", "This resource type supports read-only Chat only")
        return {"link": link, "scope": scope}

    def resolve_handoff_selection(self, session, chat_id, selection, *, request_id):
        """Read at most 20 exact public history events; browser text is never material."""
        with self._database.connect() as conn:
            context = self.handoff_source_in(conn, session, chat_id)
            context["receipts"] = {}
            for ref in selection:
                row = conn.execute("SELECT * FROM dsh_chat_inputs WHERE chat_id=? AND input_id=?",
                                   (chat_id, ref["input_id"])).fetchone()
                if (row is None or row["actor_id"] != session.actor.actor_id or row["admission"] != "submitted"
                        or row["image_delivery_state"] not in {None, "complete"}):
                    raise DshChatError("handoff_source_not_completed", "Source input is not eligible")
                context["receipts"][ref["input_id"]] = dict(row)
        native_id = context["link"]["native_id"]
        epoch = self._require_runtime().health(require_ready=False)["runtime_epoch"]
        deadline = self._clock() + 15
        messages = []
        for ref in selection:
            page = self.history(session, chat_id, request_id=request_id,
                                after=encode_cursor(native_id, epoch, ref["seq"] - 1), limit=1)
            events = page["events"]
            if self._clock() > deadline:
                raise DshChatError("history_unavailable", "History selection exceeded its read budget")
            if not events or events[0]["seq"] != ref["seq"]:
                raise DshChatError("chat_message_not_found", "Selected native event not found")
            if events[0].get("handoff") != ref:
                raise DshChatError("handoff_source_not_completed", "Selected native turn is not provably completed")
            messages.append({**ref, "content": events[0]["display"]["text"]})
        if sum(len(item["content"].encode("utf-8")) for item in messages) > 32768:
            raise DshChatError("handoff_too_large", "Selected Chat context is too large")
        return {**context, "messages": messages}

    def revalidate_handoff_selection_in(self, conn, session, chat_id, context):
        current = self.handoff_source_in(conn, session, chat_id)
        if current["link"] != context["link"]:
            raise DshChatError("scope_changed", "Source Chat binding changed")
        for message in context["messages"]:
            row = conn.execute("SELECT * FROM dsh_chat_inputs WHERE chat_id=? AND input_id=?",
                               (chat_id, message["input_id"])).fetchone()
            if row is None or dict(row) != context["receipts"][message["input_id"]]:
                raise DshChatError("handoff_source_not_completed", "Source input is no longer eligible")

    def trace(
        self, session: AuthSession, chat_id: str, *, request_id: str, event_seq: int | None = None,
    ) -> dict[str, Any]:
        link, _ = self._load(session, chat_id)
        scope = self._authorized_link(session, chat_id, link, request_id)
        runtime = self._require_runtime()
        health = runtime.health(require_ready=False)
        value = runtime.trace(link["native_id"], runtime_epoch=health["runtime_epoch"], event_seq=event_seq)
        self._check_delivery(session, chat_id, scope)
        known = {node["seq"] for node in value["nodes"]}
        nodes = [{**node, "summary": redact(node["summary"]),
                  "parent_seq": node["parent_seq"] if node["parent_seq"] in known else None,
                  **({"tool_name": redact(node["tool_name"])} if "tool_name" in node else {})} for node in value["nodes"]]
        return validate("DshTraceView", {"chat_session_id": chat_id, "nodes": nodes, "has_more": value["has_more"]})

    def _owned_in(self, conn: sqlite3.Connection, session: AuthSession, chat_id: str) -> None:
        if (not GatewaySessions.is_current_in(conn, session, now=self._clock())
                or not IdentityAdministration.user_active_in(conn, session.actor.actor_id)):
            raise DshChatError("unauthorized", "Authentication required")
        try:
            meta = self._chats.metadata_in(conn, session.actor.actor_id, chat_id)
        except ChatError as exc:
            raise DshChatError("not_found", "Chat not found") from exc
        if meta["engine"] != "dsh":
            raise DshChatError("engine_mismatch", "This Chat does not use dsh")

    def _load(self, session: AuthSession, chat_id: str) -> tuple[dict | None, dict | None]:
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._owned_in(conn, session, chat_id)
            conn.execute(
                """UPDATE dsh_chat_inputs SET admission='uncertain',error_code='dispatch_uncertain',updated_at=?
                   WHERE chat_id=? AND admission='reserved' AND process_epoch!=?""", (self._clock(), chat_id, self._process_epoch),
            )
            link = conn.execute("SELECT * FROM dsh_chat_links WHERE chat_id=?", (chat_id,)).fetchone()
            latest = conn.execute("SELECT * FROM dsh_chat_inputs WHERE chat_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1", (chat_id,)).fetchone()
        return dict(link) if link else None, dict(latest) if latest else None

    def _authorized_link(self, session: AuthSession, chat_id: str, link: dict | None, request_id: str) -> AuthorizedReadScope | None:
        if link is None:
            raise DshChatError("not_found", "Analysis not found")
        if link["deployment_target_id"] is None:
            return None
        scope = self._authorization.authorize_resource_read(session, link["deployment_target_id"], request_id=request_id)
        self._binding(link, scope)
        return scope

    @staticmethod
    def _binding(link: dict | None, scope: AuthorizedReadScope | None) -> None:
        if link is not None and (link["deployment_target_id"] != (scope.deployment_target_id if scope else None)
                                 or link["binding_fingerprint"] != (scope.binding_fingerprint if scope else None)):
            raise DshChatError("scope_changed", "The Chat resource binding changed")

    def _check_delivery(self, session: AuthSession, chat_id: str, scope: AuthorizedReadScope | None) -> None:
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._owned_in(conn, session, chat_id)
            if scope:
                self._authorization.revalidate_in(conn, scope)

    def _ready_model(self, request_id: str, health: dict, *, images: bool = False) -> tuple[str, int]:
        try:
            status = self._model_status(request_id) if self._model_status else None
            runtime = status["runtime"]
            revision = status["configuration_revision"]
            window = status["context_window_tokens"]
            if (status["readiness"] != "ready" or runtime["state"] != "ready"
                    or type(window) is not int or not MIN_CONTEXT_WINDOW_TOKENS <= window <= MAX_CONTEXT_WINDOW_TOKENS
                    or not isinstance(revision, str) or not revision
                    or runtime["active_model_revision"] != revision
                    or runtime["runtime_epoch"] != health["runtime_epoch"]):
                raise ValueError("Model is not active")
        except (OSError, TypeError, ValueError, KeyError):
            raise DshChatError("provider_not_ready", "Model Provider is not ready") from None
        if images and status.get("image_input_supported") is not True:
            raise DshChatError("image_input_unsupported", "当前模型不支持图片上下文，请恢复vision或显式新建对话")
        return revision, window

    def _require_runtime(self) -> DshRuntimeClient:
        if self._runtime is None:
            raise DshRuntimeError("runtime_unavailable", "dsh runtime is not configured")
        return self._runtime

    def _profile(self, health: dict, link: dict | None) -> None:
        try:
            digest = self._admit_profile()
        except ValueError as exc:
            raise DshChatError("plugin_not_admitted", "The deployed profile is not currently admitted") from exc
        if digest != health["profile_digest"] or (link is not None and digest != link["profile_digest"]):
            raise DshChatError("profile_mismatch", "Approved profile does not match the runtime")

    @staticmethod
    def _continuable(value: dict, native: dict, native_id: str, epoch: str) -> None:
        try:
            decode_cursor(value["expected_cursor"], native_id=native_id, runtime_epoch=epoch)
        except DshContractError as exc:
            raise DshChatError("stale_cursor", "Refresh the analysis before continuing") from exc
        if value["expected_cursor"] != native["cursor"]:
            raise DshChatError("stale_cursor", "Analysis progress changed")
        if native["execution"] not in {"completed", "interrupted", "failed"}:
            raise DshChatError("input_in_progress", "The native turn is active or its outcome is unknown")

    @staticmethod
    def _delivery_state(native: dict, latest: dict | None) -> dict:
        delivery = ({"state": latest["image_delivery_state"]} if latest and latest.get("image_delivery_state") else None)
        if delivery and delivery["state"] != "complete":
            execution = "failed" if delivery["state"] == "failed" else "running" if native["execution"] == "running" else "unknown"
            return {**{key: val for key, val in native.items() if key != "result"}, "execution": execution, "stop_reason": None,
                    **({"result": {"text": "图片未完整提交给模型，本轮未完成图片分析", "fact_refs": []}} if execution == "failed" else {})}
        if latest and latest["admission"] in {"reserved", "uncertain", "submitted"}:
            associated = (native.get("input_operation_id") == latest["input_id"]
                          and native.get("model_revision") == latest["model_revision"]
                          and latest.get("capacity_class") in {"interactive", "alert"}
                          and native.get("capacity_class") == latest["capacity_class"]
                          and native.get("input_runtime_epoch") == latest["runtime_epoch"]
                          and native.get("input_profile_digest") == latest["input_profile_digest"]
                          and native.get("input_seq", -1) >= 0)
            terminal = native["execution"] in {"completed", "interrupted", "failed"}
            proved = (associated and native.get("turn_start_seq", -1) >= 0
                      and native.get("turn_end_seq", -1) > max(native["input_seq"], native["turn_start_seq"])
                      and terminal)
            if not associated or ((terminal or latest["admission"] != "submitted") and not proved):
                return {**{key: val for key, val in native.items() if key != "result"}, "execution": "unknown", "stop_reason": None}
        if delivery and not (native.get("input_operation_id") == latest["input_id"]
                             and native.get("model_revision") == latest["model_revision"]):
            return {**{key: val for key, val in native.items() if key != "result"}, "execution": "unknown", "stop_reason": None}
        return native

    def _existing(self, session: AuthSession, chat_id: str, key: str, digest: str) -> dict | None:
        with self._database.connect() as conn:
            self._owned_in(conn, session, chat_id)
            return self._existing_in(conn, chat_id, key, digest)

    @staticmethod
    def _existing_in(conn: sqlite3.Connection, chat_id: str, key: str, digest: str) -> dict | None:
        row = conn.execute("SELECT * FROM dsh_chat_inputs WHERE chat_id=? AND idempotency_key=?", (chat_id, key)).fetchone()
        if row is None:
            return None
        if row["request_hash"] != digest:
            raise DshChatError("idempotency_conflict", "Input conflicts with its original request")
        return DshChat._receipt(row)

    def _record_command_in(self, conn: sqlite3.Connection, session: AuthSession, chat_id: str, input_id: str, command: str) -> None:
        self._owned_in(conn, session, chat_id)
        conn.execute("UPDATE dsh_chat_inputs SET command_ref=? WHERE input_id=? AND admission='reserved'", (command, input_id))

    def _finish(self, input_id: str, admission: str, error_code: str | None, scope: AuthorizedReadScope, request_id: str,
                *, rejected_capability: str | None = None) -> dict:
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._finish_in(conn, input_id, admission, error_code, scope, request_id,
                                   rejected_capability=rejected_capability)

    def _finish_in(self, conn: sqlite3.Connection, input_id: str, admission: str, error_code: str | None,
                   scope: AuthorizedReadScope, request_id: str, *, rejected_capability: str | None = None) -> dict:
        if rejected_capability is not None:
            self._tool_access.reject_dispatch_in(conn, capability=rejected_capability)
        known = conn.execute("SELECT admission,native_message_id FROM dsh_chat_inputs WHERE input_id=?", (input_id,)).fetchone()
        if admission == "uncertain" and known and known["native_message_id"]:
            admission, error_code = "submitted", None
        conn.execute("UPDATE dsh_chat_inputs SET admission=?,error_code=?,updated_at=? WHERE input_id=?",
                     (admission, error_code, self._clock(), input_id))
        row = conn.execute("SELECT * FROM dsh_chat_inputs WHERE input_id=?", (input_id,)).fetchone()
        if row is None:
            raise DshChatError("not_found", "Chat not found")
        self._audit_in(conn, scope, input_id, request_id, admission, row["command_ref"], error_code)
        return self._receipt(row)

    @staticmethod
    def _receipt(row: Any) -> dict:
        keys = row.keys() if hasattr(row, "keys") else ()
        image_state = row["image_delivery_state"] if "image_delivery_state" in keys else None
        return {"input_id": row["input_id"], "chat_session_id": row["chat_id"], "action": row["action"],
                "admission": row["admission"], "model_revision": row["model_revision"],
                **({"client_request_id": row["client_request_id"]} if "client_request_id" in keys and row["client_request_id"] else {}), **({"error_code": row["error_code"]} if row["error_code"] else {}),
                **({"image_delivery": {"state": row["image_delivery_state"], "error_code": row["image_delivery_error_code"]}}
                   if image_state else {})}

    def _record_delivery(self, session, chat_id, link, latest, native, request_id):
        if not latest or not latest.get("image_delivery_state"):
            return latest
        outcome = native.get("image_delivery")
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._owned_in(conn, session, chat_id)
            row = conn.execute("SELECT * FROM dsh_chat_inputs WHERE input_id=? AND chat_id=?", (latest["input_id"], chat_id)).fetchone()
            if row["image_delivery_state"] in {"complete", "failed"}:
                return dict(row)
            state, error, seq = "unknown", None, None
            if (outcome and outcome["operation_id"] == row["input_id"] == native.get("input_operation_id")
                    and outcome["native_id"] == link["native_id"] and outcome["model_revision"] == row["model_revision"] == native.get("model_revision")
                    # The signed read/view epoch is current; the durable proof
                    # must still name this input's original dispatch epoch.
                    and outcome["runtime_epoch"] == row["runtime_epoch"]
                    and native.get("input_runtime_epoch") == row["runtime_epoch"]
                    and native.get("input_profile_digest") == row["input_profile_digest"]
                    and row["capacity_class"] is not None and native.get("capacity_class") == row["capacity_class"]
                    and native["profile_digest"] == link["profile_digest"]
                    and outcome["turn_end_seq"] == native.get("turn_end_seq")
                    and native.get("input_seq", -1) >= 0 and native.get("turn_start_seq", -1) >= 0
                    and outcome["turn_end_seq"] > max(native["input_seq"], native["turn_start_seq"])
                    and outcome["state"] in {"complete", "failed"} and native["execution"] in {"completed", "failed", "interrupted"}):
                state, error, seq = outcome["state"], outcome["error_code"], outcome["turn_end_seq"]
            elif native["execution"] == "running":
                return dict(row)
            conn.execute("UPDATE dsh_chat_inputs SET image_delivery_state=?,image_delivery_error_code=?,image_delivery_seq=? "
                         "WHERE input_id=? AND image_delivery_state IN ('pending','unknown')", (state, error, seq, row["input_id"]))
            if state != row["image_delivery_state"]:
                self._audit_in(conn, session.actor, row["input_id"], request_id, "image_delivery_" + state, error_code=error)
            return dict(conn.execute("SELECT * FROM dsh_chat_inputs WHERE input_id=?", (row["input_id"],)).fetchone())

    def _audit_in(self, conn, scope, input_id, request_id, result, command_ref=None, error_code=None):
        insert_admin_audit(
            conn, actor_id=scope.actor_id, target_type="dsh_input", target_id=input_id,
            action="dsh_input", reason="explicit_user_input", before=None,
            after={"deployment_target_id": getattr(scope, "deployment_target_id", None),
                   "binding_fingerprint": getattr(scope, "binding_fingerprint", None),
                   "query_type": "k8s.deployment_status.v1" if isinstance(scope, AuthorizedReadScope) and scope.resource_type_revision == "k8s.deployment@1" else None,
                   "command_ref": command_ref, "error_code": error_code},
            result=result, request_id=request_id, clock=self._clock,
        )

    def _fact_refs(self, session, chat_id, link, values, reference_input_id):
        with self._database.connect() as conn:
            conn.execute("BEGIN")
            self._owned_in(conn, session, chat_id)
            scope = None
            if link["deployment_target_id"] is not None:
                scope = self._authorization.authorize_resource_read_in(conn, session, link["deployment_target_id"])
                self._binding(link, scope)
            known = {}
            if scope is not None:
                for row in conn.execute("SELECT input_id,fact_id,fact_observed_at FROM dsh_chat_inputs WHERE chat_id=? AND fact_id IS NOT NULL", (chat_id,)):
                    origin = row["input_id"]
                    known[row["fact_id"]] = {"fact_id": row["fact_id"], "origin_input_id": origin,
                        "observed_at": row["fact_observed_at"], "relation": ("unknown" if reference_input_id is None else
                            "same_input" if origin == reference_input_id else "historical")}
            if self._tool_access is not None:
                context = ToolContext("chat", chat_id, link["native_id"], session.actor.actor_id,
                                      link["deployment_target_id"], link["binding_fingerprint"])
                selected = self._tool_access.historical_facts_in(conn, context=context, fact_ids=values,
                    principal=ToolPrincipal("user", session.actor.actor_id, token_hash(session.token)),
                    reference_input_id=reference_input_id)
                if reference_input_id is not None:
                    fresh = self._tool_access.verified_fact_refs_in(conn, context=context, candidates=values,
                        principal=ToolPrincipal("user", session.actor.actor_id, token_hash(session.token)),
                        input_operation_id=reference_input_id)
                    selected["fact_context"]["references"] = [ref for ref in selected["fact_context"]["references"]
                        if ref["relation"] != "same_input" or ref["fact_id"] in fresh]
                known.update({ref["fact_id"]: ref for ref in selected["fact_context"]["references"]})
        return {"input_operation_id": reference_input_id,
                "references": [known[ref] for ref in dict.fromkeys(values) if ref in known]}

    @staticmethod
    def check_tool_context_in(conn: sqlite3.Connection, context: ToolContext, *, chats: ChatSessions) -> None:
        try:
            metadata = chats.metadata_in(conn, context.actor_id, context.context_id)
        except ChatError as exc:
            if exc.code == "chat_not_found":
                raise ToolAccessError("context_inactive") from None
            raise
        link = conn.execute("SELECT native_id,deployment_target_id,binding_fingerprint FROM dsh_chat_links WHERE chat_id=?",
                            (context.context_id,)).fetchone()
        if (context.context_kind != "chat" or metadata["engine"] != "dsh" or link is None
                or tuple(link) != (context.native_id, context.deployment_target_id, context.binding_fingerprint)):
            raise ToolAccessError("context_inactive")
