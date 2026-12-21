"""HTTP trust boundary for resource-type and manual target administration."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any
from urllib.parse import unquote

from .gateway_audit import GatewayAudit
from .gateway_sessions import GatewaySessions
from .resource_catalog import ResourceCatalog, ResourceCatalogError
from .resource_targets import ResourceTargets, ResourceTargetError
from .resource_types import ResourceTypes, ResourceTypeError


@dataclass(frozen=True)
class ResourceTypesHTTPAdapter:
    types: ResourceTypes
    targets: ResourceTargets
    catalog: ResourceCatalog
    sessions: GatewaySessions
    audit: GatewayAudit
    request_session: Any
    authorize_admin: Any
    require_fresh: Any
    request_id_for: Any
    error_payload: Any

    def dispatch(self, handler: Any, path: str) -> bool:
        route = _route(path)
        if route is None:
            return False
        kind, identifier, action = route
        if not (handler.command == "GET" and action is None
                or handler.command == "POST" and kind != "public" and not (identifier and action is None)):
            return False
        request_id = self.request_id_for(handler)
        verified_reason: str | None = None
        audit_target = ("resource-type" if kind in {"types", "public"} else "resource-target",
                        identifier, f"resource_{kind}_{action or handler.command.lower()}")
        session = (self.request_session(handler)[0] if kind == "public" else
                   self.authorize_admin(handler, request_id, audit_target=audit_target))
        if session is None:
            if kind == "public":
                handler.write_json(HTTPStatus.UNAUTHORIZED, self.error_payload("unauthorized", "Authentication required", request_id))
            return True
        try:
            if handler.command == "GET":
                if kind == "public":
                    views = [{key: value[key] for key in ("type_revision", "location", "identity_key", "display")}
                             for value in self.types.list(enabled_only=True)]
                    handler.write_json(HTTPStatus.OK, {"request_id": request_id, "resource_types": views})
                elif kind == "types":
                    payload = ({"resource_type": self.types.get(identifier)} if identifier else
                               {"resource_types": self.types.list()})
                    handler.write_json(HTTPStatus.OK, {"request_id": request_id, **payload})
                else:
                    handler.write_json(HTTPStatus.OK, {"request_id": request_id,
                                                       "resource_targets": self.catalog.list_state()["resource_targets"]})
                return True
            body = handler.read_json_body()
            if not isinstance(body, dict):
                raise ResourceTypeError("invalid_request", "Request must be an object")
            body = dict(body)
            reason = body.pop("reason", None)
            if not isinstance(reason, str) or not reason.strip():
                raise ResourceTypeError("reason_required", "reason is required")
            if len(reason) > 1000:
                raise ResourceTypeError("invalid_request", "Invalid reason")
            verified_reason = reason
            if not self.require_fresh(handler, session, request_id, audit_target=audit_target, reason=reason):
                return True
            fresh = self.sessions.fresh_auth_reference(session)
            if fresh is None:
                raise ResourceTypeError("fresh_auth_required", "Fresh authentication is required")
            context = dict(actor_id=session.actor.actor_id, fresh_auth_ref=fresh, reason=reason, request_id=request_id)
            if kind == "types" and identifier is None:
                changed = self.types.register(specification=body, **context)
                key, status = "resource_type", HTTPStatus.CREATED
            elif kind == "types":
                _fields(body, {"expected_seq"})
                changed = self.types.transition(identifier, state={
                    "approve": "approved", "enable": "enabled", "disable": "disabled", "revoke": "revoked",
                }[action], expected_seq=body["expected_seq"], **context)
                key, status = "resource_type", HTTPStatus.OK
            elif identifier is None:
                _fields(body, {"resource_type", "identity", "environment", "service_id"})
                changed = self.targets.register(**body, **context)
                key, status = "resource_target", HTTPStatus.CREATED
            else:
                _fields(body, set())
                changed = self.targets.retire(identifier, **context)
                key, status = "retirement", HTTPStatus.OK
            handler.write_json(status, {"request_id": request_id, key: changed})
        except sqlite3.Error:
            code, message, status = ("resource_write_failed", "Resource change was not committed",
                                     HTTPStatus.INTERNAL_SERVER_ERROR)
            self.audit.record_failure(
                actor_id=session.actor.actor_id,
                target_type=audit_target[0],
                target_id=audit_target[1],
                action=audit_target[2],
                reason=verified_reason or "unavailable_before_authorization",
                result=code,
                request_id=request_id,
            )
            handler.write_json(status, self.error_payload(code, message, request_id))
        except (ResourceTypeError, ResourceTargetError, ResourceCatalogError, TypeError, ValueError) as exc:
            code, message = getattr(exc, "code", "invalid_request"), str(exc)
            status = (HTTPStatus.NOT_FOUND if code.endswith("_not_found") else
                      HTTPStatus.CONFLICT if code.endswith("_conflict") or code in {
                          "invalid_transition", "resource_type_unavailable"} else
                      HTTPStatus.FORBIDDEN if code == "fresh_auth_required" else HTTPStatus.BAD_REQUEST)
            try:
                self.audit.denial(
                    session.actor.actor_id, audit_target, code, request_id,
                    reason=verified_reason or "unavailable_before_authorization",
                )
            except sqlite3.Error:
                self.audit.record_failure(
                    actor_id=session.actor.actor_id,
                    target_type=audit_target[0],
                    target_id=audit_target[1],
                    action=audit_target[2],
                    reason=verified_reason or "unavailable_before_authorization",
                    result=code,
                    request_id=request_id,
                )
            handler.write_json(status, self.error_payload(code, message, request_id))
        return True


def _fields(body, expected):
    if set(body) != expected:
        raise ResourceTypeError("invalid_request", "Request fields are invalid")


def _route(path):
    if path == "/api/v1/resource-types":
        return "public", None, None
    for name, kind in (("resource-types", "types"), ("resource-targets", "targets")):
        prefix = f"/api/v1/admin/{name}"
        if path == prefix:
            return kind, None, None
        if path.startswith(prefix + "/"):
            parts = [unquote(part) for part in path[len(prefix) + 1:].split("/")]
            if len(parts) == 1 and parts[0] and kind == "types":
                return kind, parts[0], None
            if len(parts) == 2 and parts[0] and parts[1] in (
                    {"approve", "enable", "disable", "revoke"} if kind == "types" else {"retire"}):
                return kind, *parts
    return None
