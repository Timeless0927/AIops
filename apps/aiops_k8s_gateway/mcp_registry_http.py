"""Public Gateway adapter for MCP Integration administration."""

from __future__ import annotations

from dataclasses import dataclass
import json
from http import HTTPStatus
from typing import Any
from urllib.parse import unquote


from .mcp_registry import MCPRegistry, MCPRegistryError


@dataclass(frozen=True)
class MCPRegistryHTTPAdapter:
    registry: MCPRegistry
    authorize_admin: Any
    require_fresh: Any
    request_id_for: Any
    error_payload: Any
    record_failure: Any

    def dispatch(self, handler: Any, route_path: str, *, verification_probes=None) -> bool:
        path = route_path
        registry = self.registry
        authorize_admin = self.authorize_admin
        require_fresh = self.require_fresh
        request_id_fn = self.request_id_for
        error_payload = self.error_payload
        route = _route(path)
        if route is None:
            return False
        kind, integration_id = route
        request_id = request_id_fn(handler)
        action = (
            "mcp_integration_verify" if kind == "verify"
            else "mcp_integration_create" if integration_id is None
            else "mcp_integration_update"
        )
        audit_target = ("mcp_integration", integration_id, action)
        session = authorize_admin(handler, request_id, audit_target=audit_target)
        if session is None:
            return True
        if handler.command == "GET":
            try:
                if integration_id is None:
                    handler.write_json(
                        HTTPStatus.OK,
                        {"request_id": request_id, "mcp_integrations": registry.list()},
                    )
                else:
                    handler.write_json(
                        HTTPStatus.OK,
                        {"request_id": request_id, "mcp_integration": registry.get(integration_id)},
                    )
            except MCPRegistryError as exc:
                _write_error(handler, exc, request_id, error_payload)
            return True
        # Identity and registry operations retain ownership of their own audits.
        validating_request = True
        verified_reason = None
        try:
            payload = handler.read_json_body()
            if not isinstance(payload, dict):
                raise MCPRegistryError("invalid_request", "MCP Integration request must be an object")
            reason = payload.pop("reason", "")
            if not isinstance(reason, str) or not reason.strip():
                raise MCPRegistryError("reason_required", "reason is required")
            if len(reason.strip()) > 1000 or "\x00" in reason:
                raise MCPRegistryError("invalid_request", "reason is invalid")
            verified_reason = reason.strip()
            if not require_fresh(
                handler, session, request_id, audit_target=audit_target, reason=verified_reason,
            ):
                return True
            if kind == "verify":
                if payload:
                    raise MCPRegistryError("invalid_request", "MCP verification fields are invalid")
                validating_request = False
                result = registry.verify(
                    integration_id or "", actor_id=session.actor.actor_id,
                    reason=reason, request_id=request_id,
                    probe=verification_probes.get(integration_id) if verification_probes is not None else None,
                )
                status = HTTPStatus.OK
            elif integration_id is None and handler.command == "POST":
                _fields(payload, {"name", "endpoint", "capabilities", "enabled"}, {"credential"})
                credential = payload.pop("credential", None)
                validating_request = False
                result = registry.create(
                    **payload, credential=credential,
                    actor_id=session.actor.actor_id, reason=reason, request_id=request_id,
                )
                status = HTTPStatus.CREATED
            elif integration_id is not None and handler.command == "PATCH":
                _fields(
                    payload,
                    {"name", "endpoint", "capabilities", "enabled", "expected_revision"},
                    {"credential"},
                )
                credential = payload.pop("credential", None)
                validating_request = False
                result = registry.update(
                    integration_id, **payload, credential=credential,
                    actor_id=session.actor.actor_id, reason=reason, request_id=request_id,
                )
                status = HTTPStatus.OK
            else:
                return False
        except (TypeError, ValueError, json.JSONDecodeError, MCPRegistryError) as exc:
            error_value = exc if isinstance(exc, MCPRegistryError) else MCPRegistryError("invalid_request", str(exc))
            if validating_request:
                self.record_failure(
                    actor_id=session.actor.actor_id,
                    target_type="mcp_integration", target_id=integration_id, action=action,
                    reason=verified_reason or "unavailable_before_authorization",
                    result=error_value.code, request_id=request_id,
                )
            _write_error(handler, error_value, request_id, error_payload)
            return True
        handler.write_json(status, {"request_id": request_id, "mcp_integration": result})
        return True


def _route(path: str) -> tuple[str, str | None] | None:
    prefix = "/api/v1/admin/mcp-integrations"
    if path == prefix:
        return "collection", None
    if not path.startswith(prefix + "/"):
        return None
    parts = [unquote(part) for part in path[len(prefix) + 1:].split("/") if part]
    if len(parts) == 1:
        return "detail", parts[0]
    if len(parts) == 2 and parts[1] == "verify":
        return "verify", parts[0]
    return None


def _fields(payload: dict[str, object], required: set[str], optional: set[str]) -> None:
    fields = set(payload)
    required = required | {"scopes"}
    if not required <= fields <= required | optional:
        raise MCPRegistryError("invalid_request", "MCP Integration request fields are invalid")


def _write_error(handler, exc: MCPRegistryError, request_id: str, error_payload) -> None:
    status = (
        HTTPStatus.NOT_FOUND if exc.code == "integration_not_found"
        else HTTPStatus.CONFLICT if exc.code in {"revision_conflict", "integration_conflict"}
        else HTTPStatus.FORBIDDEN if exc.code == "capability_denied"
        else HTTPStatus.SERVICE_UNAVAILABLE if exc.code in {"encryption_failed", "integration_unavailable"}
        else HTTPStatus.BAD_REQUEST
    )
    handler.write_json(status, error_payload(exc.code, str(exc), request_id))
