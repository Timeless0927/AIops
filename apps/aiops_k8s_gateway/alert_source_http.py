"""In-memory-dispatchable source management and authenticated webhook HTTP adapter."""
from __future__ import annotations

import sqlite3
import uuid
from urllib.parse import unquote

from aiops.contracts.alert_sources import AlertSourceError, MAX_BODY_BYTES, identifier
from aiops.domain.identity import IdentityError
from .incident import IncidentError


class AlertSourceHTTPAdapter:
    def __init__(self, sources, incidents, identity, audit):
        self._sources, self._incidents = sources, incidents
        self._identity, self._audit = identity, audit

    def dispatch(self, handler, route_path):
        parts = route_path.split("/")
        management = len(parts) in {5, 6} and parts[:4] == ["", "api", "v1", "alert-sources"]
        ingress = len(parts) == 4 and parts[:3] == ["", "webhooks", "alertmanager"]
        if not management and not ingress:
            return False
        if management and not ((len(parts) == 5 and handler.command in {"GET", "PUT"}) or
                               (len(parts) == 6 and parts[5] == "revoke" and handler.command == "POST")):
            return False
        if ingress and handler.command != "POST":
            return False
        request_id = f"alertmanager-{uuid.uuid4().hex}"
        session, source_id = None, None
        try:
            request_id = identifier(handler.headers.get("X-Request-ID") or request_id)
            source_id = identifier(unquote(parts[4] if management else parts[3]))
            if ingress:
                raw = self._body(handler)
                verified = self._sources.authenticate(source_id, raw, dict(handler.headers), request_id)
                result = self._incidents.ingest_source(verified.signals, verified_ingress=verified, request_id=request_id)
            else:
                session = self._identity.require_admin_session(handler)
                if handler.command == "GET":
                    result = self._sources.get(source_id)
                    if result is None:
                        raise AlertSourceError("source_not_found", "Source not found")
                else:
                    # Identity owner performs the actual fresh-auth decision; Module repeats in its transaction.
                    if not self._identity.require_fresh_auth(
                        handler, session, request_id, audit_target=("alert_source", source_id, "alert_source_manage"),
                        reason="manage alert source",
                    ):
                        return True
                    import json
                    raw = self._body(handler)
                    try:
                        payload = json.loads(raw)
                    except (ValueError, UnicodeError, RecursionError):
                        raise AlertSourceError("invalid_request", "Invalid JSON") from None
                    fields = {"expected_revision", "reason"} | ({"config"} if handler.command == "PUT" else set())
                    if not isinstance(payload, dict) or set(payload) != fields:
                        raise AlertSourceError("invalid_request", "Invalid management fields")
                    method = self._sources.configure if handler.command == "PUT" else self._sources.revoke
                    result = method(source_id, session=session, request_id=request_id, **payload)
            handler.write_json(200, result)
        except (AlertSourceError, IdentityError, IncidentError) as exc:
            actor = session.actor.actor_id if session is not None else getattr(exc, "actor_id", None)
            audited = self._audit.record_failure(actor_id=actor, target_type="alert_source", target_id=source_id,
                                                  action="alert_source_manage" if management else "alert_source_receive",
                                                  reason=exc.code, result="denied", request_id=request_id)
            status = {"unauthorized": 401, "untrusted_ingress": 401, "forbidden": 403, "csrf_required": 403,
                      "fresh_auth_required": 403, "source_not_found": 404, "revision_conflict": 409,
                      "fingerprint_conflict": 409, "credential_unavailable": 503, "source_unavailable": 503}.get(exc.code, 400)
            self._error(handler, status if audited else 503, exc.code if audited else "audit_unavailable", request_id)
        except sqlite3.Error:
            self._error(handler, 503, "storage_unavailable", request_id)
        return True

    @staticmethod
    def _body(handler):
        try:
            size = int(handler.headers.get("Content-Length", "0"))
        except (ValueError, TypeError):
            raise AlertSourceError("invalid_request", "Invalid Content-Length") from None
        if not 0 < size <= MAX_BODY_BYTES:
            raise AlertSourceError("invalid_request", "Invalid body size")
        raw = handler.rfile.read(size)
        if len(raw) != size:
            raise AlertSourceError("invalid_request", "Truncated body")
        return raw

    @staticmethod
    def _error(handler, status, code, request_id):
        handler.write_json(status, {"ok": False, "error": {"code": code, "message": "Alert source request rejected"},
                                    "request_id": request_id})
