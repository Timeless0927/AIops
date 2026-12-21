"""Authorized display of retained tool facts from one Investigation input.

This read never reconciles native execution or acquires evidence. Original
input authority and the current human viewer must both still authorize the
same frozen resource; neither an alert nor administrator visibility suffices.
"""
from __future__ import annotations

import json
import sqlite3

from aiops.contracts.dsh import validate
from aiops.domain.identity import AuthSession

from .gateway_sessions import GatewaySessions
from .identity_administration import IdentityAdministration
from .resource_authorization import ResourceReadError
from .tool_facts import ToolFacts

MAX_FACT_IDS = 20
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class InvestigationFactsError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class InvestigationFacts:
    def __init__(self, database, *, authorization, clock):
        self.database, self.authorization, self.clock = database, authorization, clock

    def read(self, session, investigation_id, *, input_operation_id, fact_ids, request_id):
        """Return original accepted payloads/display, committing only read audit."""
        target_id = None
        try:
            with self.database.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                now = self.clock()
                self._authenticate(conn, session, now)
                if (not _identifier(investigation_id) or "/" in investigation_id
                        or not _identifier(input_operation_id) or type(fact_ids) is not list
                        or not 1 <= len(fact_ids) <= MAX_FACT_IDS
                        or any(not _identifier(value) for value in fact_ids)
                        or len(set(fact_ids)) != len(fact_ids)):
                    raise InvestigationFactsError("invalid_request")
                original, viewer = self._scopes(conn, session, investigation_id, input_operation_id, now)
                target_id = viewer.deployment_target_id
                facts = ToolFacts.accepted_evidence_in(conn, investigation_id=investigation_id,
                    input_id=input_operation_id, fact_ids=fact_ids, now=now)
                response = validate("DshFactsResponse", {
                    "request_id": request_id, "facts": facts,
                    "fact_context": {"input_operation_id": input_operation_id, "references": [
                        {"fact_id": item["fact"]["fact_id"], "origin_input_id": input_operation_id,
                         "observed_at": item["fact"]["observed_at"], "relation": "same_input"}
                        for item in facts]},
                })
                # Match write_json's encoding, including ASCII escapes.
                if len(json.dumps(response, sort_keys=True, separators=(",", ":")).encode("utf-8")) > MAX_RESPONSE_BYTES:
                    raise InvestigationFactsError("response_too_large")
                final_now = self.clock()
                self._authenticate(conn, session, final_now)
                final_original, final_viewer = self._scopes(
                    conn, session, investigation_id, input_operation_id, final_now)
                if _scope_key(original) != _scope_key(final_original) or _scope_key(viewer) != _scope_key(final_viewer):
                    raise InvestigationFactsError("not_found")
                self.authorization.audit_authorized_in(conn, final_viewer, request_id,
                    "investigation_facts_read", "succeeded")
            return response
        except ResourceReadError:
            failure = InvestigationFactsError("not_found")
        except InvestigationFactsError as exc:
            failure = exc
        except (sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError, RecursionError, OverflowError):
            failure = InvestigationFactsError("facts_read_failed")
        # Never deliver a selected payload when either audit transaction fails.
        if isinstance(session, AuthSession):
            try:
                self.authorization.audit_denial(session, target_id, request_id, failure.code)
            except (sqlite3.Error, ValueError, TypeError, RuntimeError):
                raise InvestigationFactsError("facts_read_failed") from None
        raise failure from None

    @staticmethod
    def _authenticate(conn, session, now):
        if (not isinstance(session, AuthSession)
                or not GatewaySessions.is_current_in(conn, session, now=now)
                or not IdentityAdministration.user_active_in(conn, session.actor.actor_id)):
            raise InvestigationFactsError("unauthorized")

    def _scopes(self, conn, session, investigation_id, input_id, now):
        original = self.authorization.authorize_evidence_read_in(conn,
            investigation_id=investigation_id, input_id=input_id, now=now)
        viewer = self.authorization.authorize_user_read_in(conn, session,
            original.deployment_target_id, now=now)
        if _scope_key(original) != _scope_key(viewer):
            raise InvestigationFactsError("not_found")
        return original, viewer


def _scope_key(scope):
    return (scope.deployment_target_id, scope.binding_fingerprint,
            scope.resource_type_revision, scope.environment)


def _identifier(value):
    return isinstance(value, str) and 1 <= len(value) <= 200
