"""Authenticated HTTP adapter for V1 Incident reads."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from typing import Any, Callable
from urllib.parse import unquote

from .incident import IncidentError, IncidentService
from .user_incident_resolution import UserIncidentResolutionError


@dataclass(frozen=True)
class IncidentHTTPAdapter:
    actor_view: Any
    incidents: IncidentService
    changes: Any
    phase_approvals: Any
    request_session: Any
    request_id_for: Any
    error_payload: Any
    resolutions: Any = None
    csrf_valid: Any = None
    audit: Any = None

    def _resolve(self, handler, incident_id):
        request = self.request_id_for(handler)
        session, mode = self.request_session(handler)
        try:
            if session is None:
                raise UserIncidentResolutionError('unauthorized', 401, 'Authentication required')
            if mode == 'cookie' and (self.csrf_valid is None or not self.csrf_valid(handler, session.token)):
                raise UserIncidentResolutionError('csrf_required', 403, 'Missing or invalid CSRF token')
            if self.resolutions is None:
                raise UserIncidentResolutionError('resolution_owner_unavailable', 503, 'Resolution owner unavailable')
            body = handler.read_json_body()
        except (TypeError, ValueError) as exc:
            error = exc if isinstance(exc, UserIncidentResolutionError) else UserIncidentResolutionError(
                'invalid_request', 400, 'Invalid JSON request')
            if self.audit is not None:
                self.audit.record_failure(actor_id=session.actor.actor_id if session else None,
                    target_type='incident', target_id=incident_id, action='incident_manual_resolution',
                    reason=error.code, result='denied', request_id=request)
            handler.write_json(error.status, self.error_payload(error.code, error.message, request))
            return True
        try:
            result = self.resolutions.resolve(session, incident_id, body, request)
            handler.write_json(HTTPStatus.OK, {'request_id': request, 'resolution': result})
        except UserIncidentResolutionError as exc:
            payload = self.error_payload(exc.code, exc.message, request)
            if exc.blockers:
                payload['blockers'] = exc.blockers
            handler.write_json(exc.status, payload)
        return True

    def dispatch(self, handler: Any, route_path: str) -> bool:
        if route_path.startswith('/api/v1/incidents/') and route_path.endswith('/manual-resolution'):
            incident_id = unquote(route_path[len('/api/v1/incidents/'):-len('/manual-resolution')])
            if not incident_id or '/' in incident_id or handler.command != 'POST':
                return False
            return self._resolve(handler, incident_id)
        actor_view = self.actor_view
        incidents = self.incidents
        changes = self.changes
        phase_approvals = self.phase_approvals
        request_session = self.request_session
        request_id_for = self.request_id_for
        error_payload = self.error_payload
        if route_path == "/api/v1/incidents":
            incident_id = None
        elif route_path.startswith("/api/v1/incidents/") and route_path.endswith("/workbench"):
            incident_id = unquote(route_path[len("/api/v1/incidents/") : -len("/workbench")]).strip("/")
            if not incident_id or "/" in incident_id:
                return False
        else:
            return False

        request_id = request_id_for(handler)
        session, _ = request_session(handler)
        if session is None:
            handler.write_json(HTTPStatus.UNAUTHORIZED, error_payload("unauthorized", "authentication required", request_id))
            return True
        actor = actor_view(session.actor)
        capabilities = list(actor["capabilities"])
        if "view_incident" not in capabilities:
            handler.write_json(HTTPStatus.FORBIDDEN, error_payload("forbidden", "access denied", request_id))
            return True
        team_ids = None if actor["is_platform_administrator"] else incidents.team_ids_for_actor(session.actor.actor_id)
        if incident_id is None:
            handler.write_json(
                HTTPStatus.OK,
                {"request_id": request_id, "incidents": incidents.list_incidents(team_ids=team_ids)},
            )
            return True
        try:
            snapshot = incidents.workbench(
                incident_id, team_ids=team_ids, actor_capabilities=capabilities, viewer_session=session,
            )
        except IncidentError as exc:
            if exc.code not in {"unauthorized", "recommendation_display_failed"}:
                raise
            status = HTTPStatus.UNAUTHORIZED if exc.code == "unauthorized" else HTTPStatus.INTERNAL_SERVER_ERROR
            message = "authentication required" if exc.code == "unauthorized" else "recommendation display unavailable"
            handler.write_json(status, error_payload(exc.code, message, request_id))
            return True
        if snapshot is None:
            handler.write_json(HTTPStatus.NOT_FOUND, error_payload("not_found", "incident not found", request_id))
            return True
        projected = snapshot
        projected["change_requests"] = changes.list_for_incident_for_actor(
            incident_id, actor_id=session.actor.actor_id,
            phase_access=partial(phase_approvals.access_for_projection, request_id=request_id),
        )
        handler.write_json(HTTPStatus.OK, {"request_id": request_id, **projected})
        return True
