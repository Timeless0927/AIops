"""Authenticated public V1 adapter for explicit dsh Chat analysis."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from aiops.contracts.dsh import DshContractError

from .chat_attachments import ChatAttachmentError
from .dsh_chat import DshChat, DshChatError
from .dsh_runtime_client import DshRuntimeError
from .resource_authorization import ResourceReadError


@dataclass(frozen=True)
class DshChatHTTPAdapter:
    dsh_chat: DshChat
    request_session: Callable
    csrf_valid: Callable
    request_id_for: Callable
    error_payload: Callable

    def dispatch(self, handler: Any, route_path: str) -> bool:
        delivery = re.fullmatch(r"/api/v1/chat/sessions/([^/]*)/analysis/inputs/([^/]*)/image-delivery", route_path)
        match = delivery or re.fullmatch(r"/api/v1/chat/sessions/([^/]+)/analysis(?:/(inputs|history|trace|facts))?", route_path)
        if match is None:
            return False
        headers = {"Cache-Control": "no-store"} if delivery else {}
        request_id = self.request_id_for(handler)
        session, mode = self.request_session(handler)
        if session is None:
            handler.write_json(401, self.error_payload("unauthorized", "Authentication required", request_id), headers=headers)
            return True
        if handler.command != "GET" and mode == "cookie" and not self.csrf_valid(handler, session.token):
            handler.write_json(403, self.error_payload("csrf_required", "Missing or invalid CSRF token", request_id), headers=headers)
            return True
        chat_id, kind = unquote(match[1]), "image-delivery" if delivery else match[2] or "analysis"
        try:
            if not 1 <= len(chat_id) <= 200:
                raise DshContractError("Invalid Chat ID")
            params = parse_qs(urlparse(handler.path).query, keep_blank_values=True)
            allowed = {"after", "limit"} if kind == "history" else {"event_seq"} if kind == "trace" else {"ids", "view", "input_operation_id"} if kind == "facts" else set()
            if set(params) - allowed or any(len(values) != 1 for values in params.values()):
                raise DshContractError("Invalid query fields")
            if delivery:
                input_id = unquote(delivery[2])
                if (not 1 <= len(input_id) <= 200 or handler.command != "GET"
                        or "?" in handler.path or handler.headers.get("Transfer-Encoding") is not None
                        or int(handler.headers.get("Content-Length", "0")) != 0):
                    raise DshContractError("Invalid image delivery request")
                handler.write_json(200, self.dsh_chat.image_delivery(session, chat_id, input_id, request_id=request_id), headers=headers)
            elif handler.command == "POST" and kind == "inputs":
                length = int(handler.headers.get("Content-Length", "0"))
                if not 0 < length <= 64 * 1024:
                    raise DshContractError("Invalid input size")
                submission, created = self.dsh_chat.submit_input(session, chat_id, handler.read_json_body(), request_id=request_id)
                handler.write_json(202 if created else 200, {"request_id": request_id, "submission": submission})
            elif handler.command == "GET" and kind == "analysis":
                handler.write_json(200, {"request_id": request_id, "analysis": self.dsh_chat.analysis(session, chat_id, request_id=request_id)})
            elif handler.command == "GET" and kind == "facts":
                view = params.get("view", [None])[0]
                operation = params.get("input_operation_id", [None])[0]
                if (view not in {"input", "history"} or (view == "input") != (operation is not None)
                        or operation is not None and not 1 <= len(operation) <= 200):
                    raise DshContractError("Invalid fact view")
                ids = params.get("ids", [""])[0].split(",")
                if not 1 <= len(ids) <= 100 or any(not 1 <= len(value) <= 200 for value in ids):
                    raise DshContractError("Invalid fact IDs")
                facts = self.dsh_chat.facts(session, chat_id, fact_ids=ids, request_id=request_id,
                                          view=view, input_operation_id=operation)
                handler.write_json(200, {"request_id": request_id, **facts})
            elif handler.command == "GET" and kind == "history":
                limit = _integer(params.get("limit", ["50"])[0], maximum=100, minimum=1)
                history = self.dsh_chat.history(session, chat_id, request_id=request_id, after=params.get("after", [None])[0], limit=limit)
                handler.write_json(200, {"request_id": request_id, "history": history})
            elif handler.command == "GET" and kind == "trace":
                seq = _integer(params["event_seq"][0]) if "event_seq" in params else None
                trace = self.dsh_chat.trace(session, chat_id, request_id=request_id, event_seq=seq)
                handler.write_json(200, {"request_id": request_id, "trace": trace})
            else:
                raise DshContractError("Invalid analysis method")
        except (DshChatError, ChatAttachmentError, ResourceReadError, DshRuntimeError, DshContractError, ValueError, TypeError) as exc:
            code = getattr(exc, "code", "invalid_request")
            status = {
                "unauthorized": 401, "not_found": 404, "engine_mismatch": 409, "scope_changed": 409,
                "stale_cursor": 409, "input_in_progress": 409, "idempotency_conflict": 409,
                "plugin_not_admitted": 409, "profile_mismatch": 409, "cluster_not_ready": 409,
                "runtime_busy": 429, "resource_read_failed": 502, "invalid_runtime_response": 502,
                "attachment_not_found": 404, "attachment_not_ready": 409, "attachment_bound": 409,
                "attachment_count_limit": 409, "attachment_total_too_large": 409,
                "attachment_unavailable": 503, "image_input_unsupported": 409, "native_input_too_large": 413,
                "image_delivery_incomplete": 409,
                "provider_not_ready": 503, "model_revision_mismatch": 409, "history_capacity_exceeded": 413, "runtime_unavailable": 503, "history_unavailable": 503, "dispatch_uncertain": 504,
            }.get(code, 400)
            result = self.error_payload(code, str(exc)[:500], request_id)
            if getattr(exc, "submission", None) is not None:
                result["submission"] = exc.submission
            handler.write_json(status, result, headers=headers)
        return True


def _integer(value: str, *, maximum: int | None = None, minimum: int = 0) -> int:
    if not re.fullmatch(r"[0-9]{1,18}", value):
        raise DshContractError("Invalid integer parameter")
    number = int(value)
    if number < minimum or maximum is not None and number > maximum:
        raise DshContractError("Integer parameter out of range")
    return number
