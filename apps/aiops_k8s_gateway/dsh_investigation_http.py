"""HTTP validation/authentication adapter for explicit Investigation inputs."""

from dataclasses import dataclass
import re
from urllib.parse import unquote, urlparse

from .dsh_investigations import DshInvestigationError
from .dsh_investigation_producers import ProducerVersionError
from .dsh_runtime_client import DshRuntimeError
from .resource_authorization import ResourceReadError


@dataclass(frozen=True)
class DshInvestigationHTTPAdapter:
    investigations: object
    request_session: object
    csrf_valid: object
    request_id_for: object
    error_payload: object

    def dispatch(self, handler, route_path):
        match = re.fullmatch(r"/api/v1/investigations/([^/]+)/analysis(?:/(inputs))?", route_path)
        if match is None:
            return False
        request_id = self.request_id_for(handler)
        session, mode = self.request_session(handler)
        if session is None:
            handler.write_json(401, self.error_payload("unauthorized", "Authentication required", request_id))
            return True
        if handler.command != "GET" and mode == "cookie" and not self.csrf_valid(handler, session.token):
            handler.write_json(403, self.error_payload("csrf_required", "Missing or invalid CSRF token", request_id))
            return True
        try:
            investigation_id = unquote(match[1])
            if not 1 <= len(investigation_id) <= 200 or "/" in investigation_id or urlparse(handler.path).query:
                raise ValueError("Invalid analysis request")
            if handler.command == "GET" and match[2] is None:
                analysis = self.investigations.analysis(session, investigation_id, request_id=request_id)
                handler.write_json(200, {"request_id": request_id, "analysis": analysis})
            elif handler.command == "POST" and match[2] == "inputs":
                if not 0 < int(handler.headers.get("Content-Length", "0")) <= 64 * 1024:
                    raise ValueError("Invalid input size")
                submission, created = self.investigations.submit_input(session, investigation_id, handler.read_json_body(), request_id=request_id)
                handler.write_json(202 if created else 200, {"request_id": request_id, "submission": submission})
            else:
                raise ValueError("Invalid analysis method")
        except (DshInvestigationError, DshRuntimeError, ResourceReadError, ProducerVersionError, ValueError, TypeError) as exc:
            code = getattr(exc, "code", "invalid_request")
            status = {"unauthorized": 401, "not_found": 404, "analysis_not_applicable": 409,
                      "scope_changed": 409, "stale_cursor": 409, "input_in_progress": 409,
                      "idempotency_conflict": 409, "profile_mismatch": 409, "plugin_not_admitted": 409,
                      "model_revision_mismatch": 409, "cluster_not_ready": 409, "runtime_busy": 429,
                      "resource_read_failed": 502, "invalid_runtime_response": 502,
                      "human_input_context_too_large": 413, "dsh_operation_not_supported": 409,
                      "producer_version_unknown": 503, "producer_descriptor_mismatch": 503, "producer_version_retired": 503,
                      "provider_not_ready": 503, "runtime_unavailable": 503, "dispatch_uncertain": 504}.get(code, 400)
            value = self.error_payload(code, "Analysis request could not be completed", request_id)
            if getattr(exc, "submission", None) is not None:
                value["submission"] = exc.submission
            handler.write_json(status, value)
        return True
