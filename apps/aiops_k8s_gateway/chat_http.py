"""Public Gateway HTTP adapter for private Chat metadata and native Handoff."""

from __future__ import annotations

import json
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from .chat_attachments import MAX_FILE_BYTES, ChatAttachmentError, ChatAttachments
from .chat_handoffs import ChatHandoffError, ChatHandoffs
from .chat_scope import ChatScopeError, freeze_chat_scope
from .chat_sessions import ChatError, ChatSessions


@dataclass(frozen=True)
class ChatHTTPAdapter:
    chats: ChatSessions
    attachments: ChatAttachments
    handoffs: ChatHandoffs
    actor_view: Callable[[Any], dict[str, object]]
    catalog: Any
    incidents: Any
    connector_status: Callable[[], list[dict[str, object]]]
    request_session: Callable[[Any], tuple[Any, str | None]]
    csrf_valid: Callable[[Any, str], bool]
    request_id_for: Callable[[Any], str]
    error_payload: Callable[[str, str, str], dict[str, object]]

    def dispatch(self, handler: Any, route_path: str) -> bool:
        chats = self.chats
        attachments = self.attachments
        handoffs = self.handoffs
        actor_view = self.actor_view
        catalog = self.catalog
        incidents = self.incidents
        connector_status = self.connector_status
        request_session = self.request_session
        csrf_valid = self.csrf_valid
        request_id_for = self.request_id_for
        error_payload = self.error_payload
        route = _route(route_path)
        if route is None:
            return False
        request_id = request_id_for(handler)
        session, auth_mode = request_session(handler)
        if session is None:
            handler.write_json(HTTPStatus.UNAUTHORIZED, error_payload("unauthorized", "authentication required", request_id))
            return True
        if handler.command in {"POST", "PATCH", "PUT", "DELETE"} and auth_mode == "cookie" and not csrf_valid(handler, session.token):
            handler.write_json(HTTPStatus.FORBIDDEN, error_payload("csrf_required", "missing or invalid CSRF token", request_id))
            return True
        owner_id = session.actor.actor_id
        kind, session_id, _message_id, attachment_id = route

        def freeze_for_actor(selection: object, *, report_unbound: bool = False) -> dict[str, object]:
            actor = actor_view(session.actor)
            if "view_incident" not in actor["capabilities"]:
                raise ChatScopeError("chat_scope_not_found", "Chat resource scope not found")
            team_ids = None if actor["is_platform_administrator"] else incidents.team_ids_for_actor(owner_id)
            workspace = catalog.list_for_actor(team_ids=team_ids, connector_status=connector_status())
            if report_unbound and isinstance(selection, dict):
                target_id = selection.get("deployment_target_id")
                for resource in workspace.get("resource_targets", []):
                    if resource["target_id"] == target_id and resource["resource_type"] != "k8s.deployment@1":
                        raise ChatHandoffError("resource_type_unsupported", "User-created Incidents require a K8s target")
                for resource in workspace.get("resource_candidates", []):
                    if (isinstance(resource, dict) and (resource.get("target_id") or resource.get("candidate_id")) == target_id
                            and resource.get("binding_state") != "bound"):
                        raise ChatHandoffError("resource_not_bound", "Deployment Target is not bound to a Service")
            incident = None
            if isinstance(selection, dict) and isinstance(selection.get("incident_id"), str):
                incident = incidents.workbench(
                    selection["incident_id"], team_ids=team_ids,
                    actor_capabilities=list(actor["capabilities"]),
                )
            return freeze_chat_scope(selection, workspace=workspace, incident=incident)

        try:
            if handler.command == "GET" and kind == "collection":
                query, filter = _listing(handler)
                handler.write_json(
                    HTTPStatus.OK,
                    {"request_id": request_id, "chat_sessions": chats.list(owner_id, query=query, filter=filter, attachment_session_ids=attachments.matching_session_ids(owner_id, query) if query else None)},
                )
            elif handler.command == "GET" and kind == "session":
                handler.write_json(HTTPStatus.OK, {"request_id": request_id, "chat_session": chats.get(owner_id, session_id or "")})
            elif handler.command == "POST" and kind == "collection":
                payload = handler.read_json_body()
                _fields(payload, {"idempotency_key"}, {"engine"})
                if payload.get("engine", "dsh") != "dsh":
                    raise ChatError("invalid_request", "Invalid Chat engine")
                chat_session = chats.create(owner_id, idempotency_key=_text(payload, "idempotency_key", 200), engine=str(payload.get("engine", "dsh")))
                handler.write_json(HTTPStatus.CREATED, {"request_id": request_id, "chat_session": chat_session})
            elif handler.command == "GET" and kind == "attachments":
                handler.write_json(HTTPStatus.OK, {"request_id": request_id, "attachments": attachments.list(owner_id, session_id or "")})
            elif handler.command == "POST" and kind == "attachments":
                payload = handler.read_json_body()
                _fields(payload, {"filename", "content_type", "size", "idempotency_key"}, set())
                if not isinstance(payload["size"], int) or isinstance(payload["size"], bool):
                    raise ChatAttachmentError("invalid_size", "文件大小无效")
                attachment = attachments.reserve(
                    owner_id, session_id or "", filename=_text(payload, "filename", 240),
                    content_type=_text(payload, "content_type", 120), declared_size=payload["size"],
                    idempotency_key=_text(payload, "idempotency_key", 200),
                )
                handler.write_json(HTTPStatus.CREATED, {"request_id": request_id, "attachment": attachment})
            elif handler.command == "GET" and kind == "attachment":
                handler.write_json(HTTPStatus.OK, {"request_id": request_id, "attachment": attachments.get(owner_id, session_id or "", attachment_id or "")})
            elif handler.command == "DELETE" and kind == "attachment":
                payload = handler.read_json_body()
                _only(payload, {"idempotency_key"})
                deleted = attachments.delete(owner_id, session_id or "", attachment_id or "", idempotency_key=_text(payload, "idempotency_key", 200))
                handler.write_json(HTTPStatus.OK, {"request_id": request_id, **deleted})
            elif handler.command == "PUT" and kind == "attachment_content":
                content = _read_binary(handler)
                key = handler.headers.get("X-Idempotency-Key") or handler.headers.get("Idempotency-Key")
                if not key or not key.strip():
                    raise ChatAttachmentError("invalid_request", "X-Idempotency-Key is required")
                attachment = attachments.upload(owner_id, session_id or "", attachment_id or "", content, idempotency_key=key.strip())
                handler.write_json(HTTPStatus.OK, {"request_id": request_id, "attachment": attachment})
            elif handler.command == "POST" and kind == "attachment_retry":
                payload = handler.read_json_body()
                _only(payload, {"idempotency_key"})
                attachment = attachments.retry(owner_id, session_id or "", attachment_id or "", idempotency_key=_text(payload, "idempotency_key", 200))
                handler.write_json(HTTPStatus.OK, {"request_id": request_id, "attachment": attachment})
            elif handler.command == "GET" and kind == "attachment_download":
                content, attachment = attachments.download(owner_id, session_id or "", attachment_id or "")
                from urllib.parse import quote
                handler.send_response(HTTPStatus.OK)
                handler.send_header("Content-Type", str(attachment["content_type"]))
                handler.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(str(attachment['filename']))}")
                handler.send_header("Content-Length", str(len(content)))
                handler.end_headers()
                handler.wfile.write(content)
            elif handler.command == "PATCH" and kind == "session":
                payload = handler.read_json_body()
                _fields(payload, {"idempotency_key"}, {"title", "pinned", "archived"})
                for field in ("pinned", "archived"):
                    if field in payload and not isinstance(payload[field], bool):
                        raise ChatError("invalid_request", f"{field} must be a boolean")
                chat_session = chats.update(
                    owner_id,
                    session_id or "",
                    idempotency_key=_text(payload, "idempotency_key", 200),
                    title=_text(payload, "title", 120) if "title" in payload else None,
                    pinned=payload.get("pinned") if isinstance(payload.get("pinned"), bool) else None,
                    archived=payload.get("archived") if isinstance(payload.get("archived"), bool) else None,
                )
                handler.write_json(HTTPStatus.OK, {"request_id": request_id, "chat_session": chat_session})
            elif handler.command == "DELETE" and kind == "session":
                payload = handler.read_json_body()
                _only(payload, {"idempotency_key"})
                deleted = chats.delete(
                    owner_id,
                    session_id or "",
                    idempotency_key=_text(payload, "idempotency_key", 200),
                )
                handler.write_json(HTTPStatus.OK, {"request_id": request_id, **deleted})
            elif handler.command == "POST" and kind == "handoffs":
                payload = handler.read_json_body()
                engine = chats.get(owner_id, session_id or "")["engine"]
                if engine != "dsh":
                    raise ChatError("engine_mismatch", "Handoff selection does not match the Chat engine")
                _fields(payload, {"native_selection", "idempotency_key", "target"}, set())
                actor = actor_view(session.actor)
                if "manage_investigation" not in actor["capabilities"]:
                    raise ChatHandoffError("forbidden", "manage_investigation capability is required")
                team_ids = None if actor["is_platform_administrator"] else incidents.team_ids_for_actor(owner_id)
                target = payload.get("target")
                if not isinstance(target, dict):
                    raise ChatHandoffError("invalid_handoff", "Handoff target is required")
                source = {"session": session, "native_selection": payload["native_selection"], "request_id": request_id}
                if target.get("type") == "existing_incident" and set(target) == {"type", "incident_id"}:
                    handoffs.authorize_scope(session=session, session_id=session_id or "", native=True,
                        team_ids=team_ids, selection={"incident_id": target.get("incident_id")},
                        idempotency_key=_text(payload, "idempotency_key", 200))
                    handoff = handoffs.execute_native(
                        **source, session_id=session_id or "",
                        idempotency_key=_text(payload, "idempotency_key", 200),
                        target_incident_id=target.get("incident_id"),
                    )
                elif target.get("type") == "user_created_incident" and set(target) == {"type", "problem_summary", "scope"}:
                    handoffs.authorize_scope(session=session, session_id=session_id or "", native=True,
                        team_ids=team_ids, selection=target.get("scope"), idempotency_key=_text(payload, "idempotency_key", 200))
                    handoff = handoffs.execute_native(
                        **source, session_id=session_id or "",
                        idempotency_key=_text(payload, "idempotency_key", 200),
                        problem_summary=target.get("problem_summary"),
                        frozen_scope=freeze_for_actor(target.get("scope"), report_unbound=True),
                    )
                else:
                    raise ChatHandoffError("invalid_handoff", "Handoff target is invalid")
                handler.write_json(
                    HTTPStatus.OK if handoff["idempotent"] else HTTPStatus.CREATED,
                    {"request_id": request_id, "handoff": handoff},
                )
            else:
                return False
        except (TypeError, ValueError, json.JSONDecodeError, ChatError, ChatAttachmentError, ChatScopeError, ChatHandoffError) as exc:
            code = str(getattr(exc, "code", "invalid_request"))
            status = {
                "chat_not_found": HTTPStatus.NOT_FOUND,
                "not_found": HTTPStatus.NOT_FOUND,
                "unauthorized": HTTPStatus.UNAUTHORIZED,
                "attachment_not_found": HTTPStatus.NOT_FOUND,
                "chat_scope_not_found": HTTPStatus.NOT_FOUND,
                "chat_scope_changed": HTTPStatus.CONFLICT,
                "chat_message_not_found": HTTPStatus.NOT_FOUND,
                "handoff_target_not_found": HTTPStatus.NOT_FOUND,
                "dsh_operation_not_supported": HTTPStatus.CONFLICT,
                "handoff_source_not_completed": HTTPStatus.CONFLICT,
                "image_delivery_incomplete": HTTPStatus.CONFLICT,
                "scope_changed": HTTPStatus.CONFLICT,
                "stale_cursor": HTTPStatus.CONFLICT,
                "history_capacity_exceeded": HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "history_unavailable": HTTPStatus.SERVICE_UNAVAILABLE,
                "runtime_unavailable": HTTPStatus.SERVICE_UNAVAILABLE,
                "invalid_runtime_response": HTTPStatus.BAD_GATEWAY,
                "idempotency_conflict": HTTPStatus.CONFLICT,
                "legacy_chat_read_only": HTTPStatus.CONFLICT,
                "engine_mismatch": HTTPStatus.CONFLICT,
                "investigation_terminal": HTTPStatus.CONFLICT,
                "resource_not_bound": HTTPStatus.CONFLICT,
                "forbidden": HTTPStatus.FORBIDDEN,
                "handoff_too_large": HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "message_not_retryable": HTTPStatus.CONFLICT,
                "message_conflict": HTTPStatus.CONFLICT,
                "message_running": HTTPStatus.CONFLICT,
                "message_not_cancellable": HTTPStatus.CONFLICT,
                "attachment_not_ready": HTTPStatus.CONFLICT,
                "attachment_bound": HTTPStatus.CONFLICT,
                "attachment_not_retryable": HTTPStatus.CONFLICT,
                "attachment_immutable": HTTPStatus.CONFLICT,
                "attachment_in_progress": HTTPStatus.CONFLICT,
                "attachment_unavailable": HTTPStatus.SERVICE_UNAVAILABLE,
                "storage_unavailable": HTTPStatus.SERVICE_UNAVAILABLE,
                "attachment_too_large": HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "attachment_total_too_large": HTTPStatus.CONFLICT,
                "attachment_count_limit": HTTPStatus.CONFLICT,
                "image_input_unsupported": HTTPStatus.CONFLICT,
                "model_unavailable": HTTPStatus.SERVICE_UNAVAILABLE,
            }.get(code, HTTPStatus.BAD_REQUEST)
            handler.write_json(status, error_payload(code, str(exc), request_id))
        return True


def _route(path: str) -> tuple[str, str | None, str | None, str | None] | None:
    prefix = "/api/v1/chat/sessions"
    if path == prefix:
        return "collection", None, None, None
    if not path.startswith(prefix + "/"):
        return None
    parts = [unquote(part) for part in path[len(prefix) + 1 :].split("/") if part]
    if len(parts) == 1:
        return "session", parts[0], None, None
    if len(parts) == 2 and parts[1] in {"handoffs", "attachments"}:
        return parts[1], parts[0], None, None
    if len(parts) == 3 and parts[1] == "attachments":
        return "attachment", parts[0], None, parts[2]
    if len(parts) == 4 and parts[1] == "attachments" and parts[3] in {"content", "retry", "download"}:
        return {"content": "attachment_content", "retry": "attachment_retry", "download": "attachment_download"}[parts[3]], parts[0], None, parts[2]
    return None


def _listing(handler: Any) -> tuple[str, str]:
    query = parse_qs(urlparse(handler.path).query)
    search = str(query.get("query", [""])[0]).strip()
    filter = str(query.get("filter", ["all"])[0]).strip() or "all"
    if len(search) > 200:
        raise ChatError("invalid_request", "query is too long")
    return search, filter


def _text(payload: dict[str, object], field: str, maximum: int) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ChatError("invalid_request", f"{field} is required")
    return value.strip()


def _only(payload: dict[str, object], fields: set[str]) -> None:
    if set(payload) != fields:
        raise ChatError("invalid_request", "Chat request fields are invalid")


def _fields(payload: dict[str, object], required: set[str], optional: set[str]) -> None:
    if not required <= set(payload) <= required | optional:
        raise ChatError("invalid_request", "Chat request fields are invalid")


def _read_binary(handler: Any) -> bytes:
    try:
        length = int(handler.headers.get("Content-Length", "-1"))
    except (TypeError, ValueError) as exc:
        raise ChatAttachmentError("invalid_size", "Content-Length is invalid") from exc
    if length < 0:
        raise ChatAttachmentError("invalid_size", "Content-Length is required")
    if length > MAX_FILE_BYTES:
        handler.rfile.read(MAX_FILE_BYTES + 1)
        handler.close_connection = True
        raise ChatAttachmentError("attachment_too_large", "单个附件不能超过 20MB")
    return handler.rfile.read(length)
