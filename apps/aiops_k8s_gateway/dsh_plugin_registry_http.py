"""Gateway HTTP boundary for the administrator governed dsh plugin center."""

from __future__ import annotations

from dataclasses import dataclass
import json
from http import HTTPStatus
from typing import Any
from urllib.parse import unquote

from .dsh_plugin_registry import DSHPluginRegistry, DSHPluginRegistryError


@dataclass(frozen=True)
class DSHPluginRegistryHTTPAdapter:
    registry: DSHPluginRegistry
    authorize_admin: Any
    require_fresh: Any
    request_id_for: Any
    error_payload: Any

    def dispatch(self, handler: Any, route_path: str) -> bool:
        route = _route(route_path)
        if route is None:
            return False
        kind, target_id = route
        if kind == "sources" and handler.command == "POST":
            kind = "source_create"
        elif kind == "source_detail" and handler.command == "PATCH":
            kind = "source_update"
        elif kind in {"source_refresh", "plugin_approval", "source_detail"} and handler.command != "POST":
            _write_error(handler, DSHPluginRegistryError("method_not_allowed", "插件中心不支持该 HTTP 方法"), self.request_id_for(handler), self.error_payload, status=HTTPStatus.METHOD_NOT_ALLOWED)
            return True
        elif kind in {"sources", "plugins"} and handler.command != "GET":
            _write_error(handler, DSHPluginRegistryError("method_not_allowed", "插件中心不支持该 HTTP 方法"), self.request_id_for(handler), self.error_payload, status=HTTPStatus.METHOD_NOT_ALLOWED)
            return True
        request_id = self.request_id_for(handler)
        action = {
            "sources": "dsh_plugin_source_view",
            "source_create": "dsh_plugin_source_add",
            "source_refresh": "dsh_plugin_source_refresh",
            "source_update": "dsh_plugin_source_update",
            "plugins": "dsh_plugin_view",
            "plugin_approval": "dsh_plugin_approval",
        }[kind]
        session = self.authorize_admin(handler, request_id, audit_target=("dsh_plugin", target_id, action))
        if session is None:
            return True
        if handler.command == "GET":
            try:
                payload = (
                    {"request_id": request_id, "sources": self.registry.list_sources()}
                    if kind == "sources"
                    else {"request_id": request_id, "plugins": self.registry.list_plugins()}
                )
                handler.write_json(HTTPStatus.OK, payload)
            except DSHPluginRegistryError as exc:
                _write_error(handler, exc, request_id, self.error_payload)
            return True
        try:
            payload = handler.read_json_body()
            if not isinstance(payload, dict):
                raise DSHPluginRegistryError("invalid_request", "插件中心请求必须是对象")
            reason = payload.pop("reason", "")
            if not isinstance(reason, str) or not reason.strip():
                raise DSHPluginRegistryError("reason_required", "reason is required")
            if not self.require_fresh(
                handler, session, request_id,
                audit_target=("dsh_plugin", target_id, action), reason=reason.strip(),
            ):
                return True
            if kind == "source_create" and handler.command == "POST":
                _fields(payload, {"url"})
                result = self.registry.add_source(
                    url=payload["url"], actor_id=session.actor.actor_id,
                    reason=reason, request_id=request_id,
                )
                handler.write_json(HTTPStatus.CREATED, {"request_id": request_id, "source": result})
                return True
            if kind == "source_refresh" and handler.command == "POST":
                _fields(payload, set())
                result = self.registry.refresh_source(
                    target_id or "", actor_id=session.actor.actor_id,
                    reason=reason, request_id=request_id,
                )
                handler.write_json(HTTPStatus.OK, {"request_id": request_id, "source": result})
                return True
            if kind == "source_update" and handler.command == "PATCH":
                _fields(payload, {"enabled"})
                if not isinstance(payload["enabled"], bool):
                    raise DSHPluginRegistryError("invalid_request", "enabled must be boolean")
                result = self.registry.set_source_enabled(
                    target_id or "", enabled=payload["enabled"], actor_id=session.actor.actor_id,
                    reason=reason, request_id=request_id,
                )
                handler.write_json(HTTPStatus.OK, {"request_id": request_id, "source": result})
                return True
            if kind == "plugin_approval" and handler.command == "POST":
                _fields(payload, {"version", "approved", "expected_revision"})
                if not isinstance(payload["approved"], bool):
                    raise DSHPluginRegistryError("invalid_request", "approved must be boolean")
                if not isinstance(payload["expected_revision"], str) or not payload["expected_revision"]:
                    raise DSHPluginRegistryError("invalid_request", "expected_revision must be a non-empty string")
                result = self.registry.set_approval(
                    target_id or "", str(payload["version"]), approved=payload["approved"],
                    actor_id=session.actor.actor_id, reason=reason, request_id=request_id,
                    expected_revision=str(payload["expected_revision"]),
                )
                handler.write_json(HTTPStatus.OK, {"request_id": request_id, "plugin": result})
                return True
            return False
        except (TypeError, ValueError, json.JSONDecodeError, DSHPluginRegistryError) as exc:
            error = exc if isinstance(exc, DSHPluginRegistryError) else DSHPluginRegistryError("invalid_request", str(exc))
            _write_error(handler, error, request_id, self.error_payload)
            return True


def _route(path: str) -> tuple[str, str | None] | None:
    sources = "/api/v1/admin/dsh-plugin-sources"
    plugins = "/api/v1/admin/dsh-plugins"
    if path == sources:
        return "sources", None
    if path == sources + "/":
        return "sources", None
    if path == plugins:
        return "plugins", None
    if path.startswith(sources + "/"):
        parts = [unquote(item) for item in path[len(sources) + 1:].split("/") if item]
        if len(parts) == 1:
            return "source_detail", parts[0]
        if len(parts) == 2 and parts[1] == "refresh":
            return "source_refresh", parts[0]
    if path.startswith(plugins + "/"):
        parts = [unquote(item) for item in path[len(plugins) + 1:].split("/") if item]
        if len(parts) == 2 and parts[1] == "approve":
            return "plugin_approval", parts[0]
    return None


def _fields(payload: dict[str, object], expected: set[str]) -> None:
    if set(payload) != expected:
        raise DSHPluginRegistryError("invalid_request", "插件中心请求字段无效")


def _write_error(handler: Any, exc: DSHPluginRegistryError, request_id: str, error_payload: Any, *, status: HTTPStatus | None = None) -> None:
    status = (
        status or (HTTPStatus.NOT_FOUND if exc.code in {"source_not_found", "plugin_not_found", "version_not_found"}
        else HTTPStatus.CONFLICT if exc.code in {"source_conflict", "stale_revision", "version_withdrawn", "source_disabled", "source_not_ready"}
        else HTTPStatus.SERVICE_UNAVAILABLE if exc.code in {"index_fetch_failed"}
        else HTTPStatus.BAD_REQUEST)
    )
    handler.write_json(status, error_payload(exc.code, str(exc), request_id))
