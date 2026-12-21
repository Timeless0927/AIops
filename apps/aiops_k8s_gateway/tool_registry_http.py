"""Management HTTP trust boundary for the tool-registration owner."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any
from urllib.parse import unquote

from aiops.domain.identity import IdentityError
from .identity_http import AdminRequestDenied

from .tool_display_spec import ToolDisplayError
from .tool_registry import ToolRegistryError


@dataclass(frozen=True)
class ToolRegistryHTTPAdapter:
    registry: Any
    audit: Any
    require_admin_session: Any
    request_id_for: Any
    error_payload: Any

    def dispatch(self, handler, path):
        route = _route(path)
        if route is None:
            return False
        identifier, action = route
        if not (handler.command == "GET" and action is None
                or handler.command == "POST" and (identifier is None or action is not None)):
            return False
        request_id = self.request_id_for(handler)
        target = ("tool-registration", identifier, f"tool_{action or handler.command.lower()}")
        session = None
        actor_id = None
        reason = None
        try:
            session = self.require_admin_session(handler)
            actor_id = session.actor.actor_id
            if handler.command == "GET":
                value = ({"tool_registration": self.registry.get(identifier)} if identifier else
                         {"tool_registrations": self.registry.list()})
                handler.write_json(HTTPStatus.OK, {"request_id": request_id, **value})
                return True
            body = handler.read_json_body()
            if not isinstance(body, dict):
                raise ToolRegistryError("invalid_request", "Request must be an object")
            body = dict(body)
            candidate = body.pop("reason", None)
            if not isinstance(candidate, str) or not candidate.strip():
                raise ToolRegistryError("reason_required", "reason is required")
            if len(candidate) > 1000:
                raise ToolRegistryError("invalid_request", "Invalid reason")
            reason = candidate
            context = dict(session=session, reason=reason, request_id=request_id)
            if identifier is None:
                result = self.registry.register(specification=body, **context)
                status = HTTPStatus.CREATED
            else:
                if set(body) != {"expected_seq"}:
                    raise ToolRegistryError("invalid_request", "Invalid transition fields")
                result = self.registry.transition(identifier, expected_seq=body["expected_seq"], state={
                    "approve": "approved", "enable": "enabled", "disable": "disabled", "revoke": "revoked",
                }[action], **context)
                status = HTTPStatus.OK
            handler.write_json(status, {"request_id": request_id, "tool_registration": result})
        except sqlite3.Error:
            code = "tool_write_failed"
            self.audit.record_failure(actor_id=actor_id, target_type=target[0], target_id=target[1],
                action=target[2], reason=reason or "unavailable_before_authorization", result=code, request_id=request_id)
            handler.write_json(HTTPStatus.INTERNAL_SERVER_ERROR,
                self.error_payload(code, "Tool change was not committed", request_id))
        except (IdentityError, ToolRegistryError, ToolDisplayError, TypeError, ValueError, RecursionError, OverflowError) as exc:
            code = getattr(exc, "code", "invalid_request")
            if isinstance(exc, AdminRequestDenied):
                actor_id = exc.actor_id
            status = (HTTPStatus.UNAUTHORIZED if code == "unauthorized" else
                      HTTPStatus.NOT_FOUND if code == "tool_not_found" else
                      HTTPStatus.CONFLICT if code in {"tool_conflict", "invalid_transition"} else
                      HTTPStatus.FORBIDDEN if code in {"fresh_auth_required", "forbidden", "csrf_required"} else HTTPStatus.BAD_REQUEST)
            try:
                self.audit.denial(actor_id, target, code, request_id,
                                  reason=reason or "unavailable_before_authorization")
            except sqlite3.Error:
                self.audit.record_failure(actor_id=actor_id, target_type=target[0], target_id=target[1],
                    action=target[2], reason=reason or "unavailable_before_authorization", result=code, request_id=request_id)
            handler.write_json(status, self.error_payload(code, "Tool request was rejected", request_id))
        return True


def _route(path):
    prefix = "/api/v1/admin/tool-registrations"
    if path == prefix:
        return None, None
    if path.startswith(prefix + "/"):
        parts = [unquote(part) for part in path[len(prefix) + 1:].split("/")]
        if len(parts) == 1 and parts[0]:
            return parts[0], None
        if len(parts) == 2 and parts[0] and parts[1] in {"approve", "enable", "disable", "revoke"}:
            return tuple(parts)
    return None
