"""HTTP trust boundary for exact-input Investigation tool facts."""
import re
import sqlite3
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit

from .investigation_facts import InvestigationFactsError


@dataclass(frozen=True)
class InvestigationFactsHTTPAdapter:
    facts: object
    request_session: object
    request_id_for: object
    error_payload: object

    def dispatch(self, handler, route_path):
        match = re.fullmatch(r"/api/v1/investigations/([^/]+)/analysis/facts", route_path)
        if match is None or handler.command != "GET":
            return False
        request_id = self.request_id_for(handler)
        session, _ = self.request_session(handler)
        if session is None:
            handler.write_json(401, self.error_payload("unauthorized", "Authentication required", request_id))
            return True
        parsed = False
        try:
            query = urlsplit(handler.path).query
            if len(query.encode("utf-8")) > 64 * 1024:
                raise InvestigationFactsError("invalid_request")
            # Reject malformed escapes rather than letting unquote replace them.
            if re.search(r"%(?![0-9a-fA-F]{2})", match[1] + query):
                raise InvestigationFactsError("invalid_request")
            params = parse_qs(query, keep_blank_values=True, strict_parsing=True,
                              encoding="utf-8", errors="strict", max_num_fields=2)
            if set(params) != {"input_operation_id", "ids"} or any(len(values) != 1 for values in params.values()):
                raise InvestigationFactsError("invalid_request")
            investigation_id = unquote(match[1], errors="strict")
            parsed = True
            response = self.facts.read(session, investigation_id,
                input_operation_id=params["input_operation_id"][0], fact_ids=params["ids"][0].split(","),
                request_id=request_id)
        except (ValueError, TypeError, UnicodeError) as exc:
            code = getattr(exc, "code", "invalid_request")
            # The Module audits its own denials; parsing failures never reach it.
            if not parsed:
                try:
                    self.facts.authorization.audit_denial(session, None, request_id, code)
                except (sqlite3.Error, ValueError, TypeError, RuntimeError):
                    code = "facts_read_failed"
            status = {"unauthorized": 401, "not_found": 404,
                      "response_too_large": 413, "facts_read_failed": 500}.get(code, 400)
            handler.write_json(status, self.error_payload(code, "Investigation facts could not be read", request_id))
            return True
        handler.write_json(200, response)
        return True
