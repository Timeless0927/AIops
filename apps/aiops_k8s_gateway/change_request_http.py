"""Authenticated HTTP adapters for Change Request planning."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from typing import Any
from urllib.parse import unquote

from .change_requests import ChangeRequestError, ChangeRequests
from .incident import IncidentService
from .kubernetes_change_authorities import KubernetesChangeAuthorityError
from .secure_inputs import SecureInputError


@dataclass(frozen=True)
class ChangeRequestHTTPAdapter:
    actor_view: Any
    incidents: IncidentService
    changes: ChangeRequests
    planning: Any
    phase_approvals: Any
    request_session: Any
    csrf_valid: Any
    request_id_for: Any
    error_payload: Any

    def dispatch(self, handler: Any, route_path: str) -> bool:
        actor_view = self.actor_view
        incidents = self.incidents
        changes = self.changes
        phase_approvals = self.phase_approvals
        request_session = self.request_session
        csrf_valid = self.csrf_valid
        request_id_for = self.request_id_for
        error_payload = self.error_payload
        create_incident_id = _create_route(route_path)
        input_request_id = _input_route(route_path)
        retry_request_id = _retry_route(route_path)
        detail_request_id = _detail_route(route_path)
        if create_incident_id is None and input_request_id is None and retry_request_id is None and detail_request_id is None:
            return False
        request_id = request_id_for(handler)
        session, auth_mode = request_session(handler)
        if session is None:
            handler.write_json(HTTPStatus.UNAUTHORIZED, error_payload("unauthorized", "authentication required", request_id))
            return True
        actor = actor_view(session.actor)
        capabilities = list(actor["capabilities"])
        team_ids = None if actor["is_platform_administrator"] else incidents.team_ids_for_actor(session.actor.actor_id)
        project = lambda item: changes.project_for_actor(  # noqa: E731
            item, actor_id=session.actor.actor_id,
            phase_access=partial(phase_approvals.access_for_projection, request_id=request_id),
        )

        if handler.command == "GET" and detail_request_id is not None:
            try:
                item = changes.get(detail_request_id)
            except ChangeRequestError:
                handler.write_json(HTTPStatus.NOT_FOUND, error_payload("not_found", "Change Request not found", request_id))
                return True
            if incidents.workbench(str(item["incident_id"]), team_ids=team_ids, actor_capabilities=capabilities) is None:
                handler.write_json(HTTPStatus.NOT_FOUND, error_payload("not_found", "Change Request not found", request_id))
                return True
            handler.write_json(
                HTTPStatus.OK, {"request_id": request_id, "change_request": project(item)},
            )
            return True
        if handler.command != "POST" or (create_incident_id is None and input_request_id is None and retry_request_id is None):
            return False
        if "manage_investigation" not in capabilities:
            handler.write_json(HTTPStatus.FORBIDDEN, error_payload("forbidden", "access denied", request_id))
            return True
        if auth_mode == "cookie" and not csrf_valid(handler, session.token):
            handler.write_json(HTTPStatus.FORBIDDEN, error_payload("csrf_required", "missing or invalid CSRF token", request_id))
            return True
        try:
            payload = handler.read_json_body()
            action = "submit" if create_incident_id is not None else "retry" if retry_request_id is not None else "input"
            created, change_id, receipt = self.planning.submit(
                session, action, payload, request_id=request_id, incident_id=create_incident_id,
                change_request_id=retry_request_id or input_request_id,
            )
            handler.write_json(
                HTTPStatus.CREATED if created else HTTPStatus.OK,
                {"request_id": request_id, "change_request": project(changes.get(change_id)), "submission": receipt},
            )
        except (ChangeRequestError, KubernetesChangeAuthorityError, SecureInputError) as exc:
            status = {
                "not_found": HTTPStatus.NOT_FOUND,
                "input_not_expected": HTTPStatus.CONFLICT,
                "planning_conflict": HTTPStatus.CONFLICT,
                "planning_not_retryable": HTTPStatus.CONFLICT,
                "idempotency_conflict": HTTPStatus.CONFLICT,
                "planning_in_progress": HTTPStatus.CONFLICT,
                "planning_unknown": HTTPStatus.CONFLICT,
                "legacy_planning_read_only": HTTPStatus.CONFLICT,
                "runtime_busy": HTTPStatus.CONFLICT,
                "planning_input_too_large": HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "unauthorized": HTTPStatus.UNAUTHORIZED,
                "runtime_unavailable": HTTPStatus.SERVICE_UNAVAILABLE,
                "provider_not_ready": HTTPStatus.SERVICE_UNAVAILABLE,
                "profile_mismatch": HTTPStatus.SERVICE_UNAVAILABLE,
                "model_revision_mismatch": HTTPStatus.SERVICE_UNAVAILABLE,
                "plugin_not_admitted": HTTPStatus.SERVICE_UNAVAILABLE,
                "dispatch_uncertain": HTTPStatus.SERVICE_UNAVAILABLE,
                "scope_changed": HTTPStatus.CONFLICT,
                "cluster_not_ready": HTTPStatus.CONFLICT,
                "proposal_forbidden": HTTPStatus.FORBIDDEN,
            }.get(exc.code, HTTPStatus.BAD_REQUEST)
            result = error_payload(exc.code, exc.message, request_id)
            if hasattr(exc, "submission"):
                result.update(change_request_id=exc.change_request_id, submission=exc.submission)
            handler.write_json(status, result)
        except (TypeError, ValueError):
            handler.write_json(HTTPStatus.BAD_REQUEST, error_payload("invalid_request", "Invalid Change Request", request_id))
        return True


def _create_route(path: str) -> str | None:
    prefix = "/api/v1/incidents/"
    suffix = "/change-requests"
    if not path.startswith(prefix) or not path.endswith(suffix):
        return None
    incident_id = unquote(path[len(prefix) : -len(suffix)]).strip("/")
    return incident_id if incident_id and "/" not in incident_id else None


def _input_route(path: str) -> str | None:
    prefix = "/api/v1/change-requests/"
    suffix = "/input"
    if not path.startswith(prefix) or not path.endswith(suffix):
        return None
    request_id = unquote(path[len(prefix) : -len(suffix)]).strip("/")
    return request_id if request_id and "/" not in request_id else None


def _retry_route(path: str) -> str | None:
    prefix = "/api/v1/change-requests/"
    suffix = "/retry"
    if not path.startswith(prefix) or not path.endswith(suffix):
        return None
    request_id = unquote(path[len(prefix) : -len(suffix)]).strip("/")
    return request_id if request_id and "/" not in request_id else None


def _detail_route(path: str) -> str | None:
    prefix = "/api/v1/change-requests/"
    if not path.startswith(prefix) or path.endswith(("/input", "/retry")):
        return None
    request_id = unquote(path[len(prefix) :]).strip("/")
    return request_id if request_id and "/" not in request_id else None
