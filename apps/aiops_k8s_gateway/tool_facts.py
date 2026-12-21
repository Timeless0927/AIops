"""Tool Access fact persistence, public accepted-Evidence read and retention.

ToolFacts.accepted_evidence_in is the Module's transaction-local public read
Interface for Evidence consumers; acquisition admission remains in ToolAccess.
"""
import json
import math
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from aiops.contracts.dsh import canonical_json, validate
from aiops.contracts.observability_source import instant
from .chat_sessions import ChatError
from .resource_authorization import ResourceAuthorization, ResourceReadError
from .mcp_registry import MCPRegistry
from .tool_registry import ToolRegistry
from .tool_grants import ToolContextBinding
from .tool_provider_policy import ToolAccessError, observation_source


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return value


def _same_json(left, right):
    # Compare JSON numbers exactly as rendered, without bool coercion or float rounding.
    numbers = (int, float, Decimal)
    if type(left) in numbers and type(right) in numbers:
        return Decimal(str(left)) == Decimal(str(right))
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json(a, b) for a, b in zip(left, right))
    return left == right


class ToolFacts:
    def __init__(self, database, *, authorization, chats, clock, check_context=None):
        self._database, self._authorization, self._chats, self._clock = database, authorization, chats, clock
        self._check_context = check_context

    @staticmethod
    def anchor_in(conn, session_id):
        row = conn.execute("SELECT anchor_json FROM tool_session_anchors WHERE tool_session_id=?", (session_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def context_metadata_in(self, conn, kind, context_id, actor):
        if kind != "chat":
            return None
        try:
            return self._chats.metadata_in(conn, actor, context_id)
        except ChatError:
            raise ResourceReadError("context_inactive", "Chat is unavailable") from None

    def pin_investigation_prefetch_in(self, conn, *, grant, scope, fact, evidence, allow_pin):
        """Accept only the exact durable prefetch; never synthesize a tool call."""
        now = self._clock()
        input_id = grant['issuing_input_id']
        step_id = 'prefetch:' + input_id
        validate('DshReadFact', fact)
        if (fact['deployment_target_id'] != scope.deployment_target_id
                or fact['binding_fingerprint'] != scope.binding_fingerprint):
            raise ToolAccessError('scope_changed')
        # The trusted input owner supplies receipt_evidence_in's result from
        # this same transaction. Do not read the Investigation owner's tables.
        if len(evidence) != 1:
            raise ToolAccessError('capability_denied')
        step = evidence[0]
        if (step['id'] != step_id or step['evidence_references'] != [fact['fact_id']]
                or step['scope'] != scope.identity or step['result'] != canonical_json(fact['data']).decode()):
            raise ToolAccessError('capability_denied')
        data = fact['data']
        try:
            observed, created = instant(fact['observed_at']), instant(data.get('created_at'))
            if (not Fraction(str(now)) - 300 < observed <= Fraction(str(now))
                    or created > observed or step['state'] != 'succeeded'
                    or step['source'] != 'k8s' or step['expires_at'] <= now
                    or not data['uid'].strip() or not data['resource_version'].strip()):
                return 'unverifiable'
        except (ValueError, TypeError, KeyError):
            return 'unverifiable'
        anchor = {'metadata': {'uid': data['uid']}}
        pinned = self.anchor_in(conn, grant['tool_session_id'])
        if pinned is not None:
            return 'retained' if pinned == anchor else 'conflict'
        if not allow_pin:
            return 'ineligible'
        conn.execute("""INSERT INTO tool_session_anchors
            (tool_session_id,anchor_json,pinned_at,deployment_created_at,
             source_input_id,source_prefetch_attempt_id,source_fact_id,source_command_ref)
            VALUES (?,?,?,?,?,?,?,?)""", (grant['tool_session_id'], canonical_json(anchor).decode(), now,
                data['created_at'], input_id, step_id, fact['fact_id'], fact['command_ref']))
        return 'pinned'

    def persist_in(self, conn, grant, call_id, fact, payload, anchor, metadata):
        observed = "query_type" in fact
        if observed:
            validate("DshObservabilityToolFact", fact)
            try:
                text = payload.decode("utf-8")
                decoded = validate("DshObservabilityToolFact", json.loads(text, object_pairs_hook=_unique_object))
                exact = json.loads(text, parse_float=Decimal)
                # Both the wire value and the history decoder's value must match the fact.
                if not _same_json(fact, exact) or not _same_json(fact, decoded):
                    raise ValueError("Mismatched observability payload")
            except (ValueError, InvalidOperation, RecursionError):
                raise ValueError("Observability payload must represent its fact") from None
            call = conn.execute("""SELECT c.tool_revision FROM tool_calls c
                JOIN tool_registrations r ON r.tool_revision=c.tool_revision
                WHERE c.id=? AND c.tool_grant_id=? AND c.state='admitted'""",
                (call_id, grant["id"])).fetchone()
            if call is None:
                raise ValueError("Observability fact requires its admitted registered call")
            revision = call["tool_revision"]
        else:
            revision = fact["tool_revision"]
        if not observed and anchor is not None and self.anchor_in(conn, grant["tool_session_id"]) is None:
            conn.execute("""INSERT INTO tool_session_anchors
                (tool_session_id,anchor_json,source_tool_call_id,pinned_at,deployment_created_at)
                VALUES (?,?,?,?,?)""",
                (grant["tool_session_id"], canonical_json(anchor).decode(), call_id, self._clock(),
                 fact.get("deployment_created_at") if fact["resource_type"] == "k8s.deployment@1" else None))
        chat = grant["context_kind"] == "chat"
        conn.execute("""INSERT INTO tool_fact_payloads (fact_id,tool_call_id,chat_id,chat_expires_at,
            investigation_id,tool_revision,payload_json,created_at) VALUES (?,?,?,?,?,?,?,?)""",
            (fact["fact_id"], call_id, grant["context_id"] if chat else None,
             metadata["expires_at"] if chat else None, None if chat else grant["context_id"],
             revision, payload.decode(), self._clock()))

    def accepted_in(self, conn, *, context, fact_ids, principal, input_operation_id):
        """Read only facts acquired by this input, under current viewer rights."""
        if not isinstance(input_operation_id, str) or not 1 <= len(input_operation_id) <= 200:
            raise ValueError("An exact input operation is required")
        selected = self.historical_in(conn, context=context, fact_ids=fact_ids, principal=principal,
                                      reference_input_id=input_operation_id)
        fresh = {ref["fact_id"] for ref in selected["fact_context"]["references"]
                 if ref["relation"] == "same_input"}
        return [item for item in selected["facts"] if item["fact"]["fact_id"] in fresh]

    @staticmethod
    def accepted_evidence_in(conn, *, investigation_id, input_id, fact_ids, now):
        """Retained exact-input facts with current authority and provider identity.

        Publication closes acquisition admission, not this read of delivered
        observations. Grant lifetime/budget cannot refresh their observation.
        """
        values = list(fact_ids)
        if (len(values) > 100 or len(set(values)) != len(values)
                or any(not isinstance(value, str) or not 1 <= len(value) <= 200 for value in values)):
            raise ValueError("Expected bounded unique fact references")
        scope = ResourceAuthorization.authorize_evidence_read_in(conn,
            investigation_id=investigation_id, input_id=input_id, now=now)
        session = conn.execute("SELECT * FROM tool_sessions WHERE context_kind='investigation' AND context_id=?",
                               (investigation_id,)).fetchone()
        link = conn.execute("SELECT native_id FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone()
        if session is None or link is None or session["native_id"] != link[0] or any(session[key] != expected for key, expected in (
                ("deployment_target_id", scope.deployment_target_id), ("binding_fingerprint", scope.binding_fingerprint),
                ("resource_type_revision", scope.resource_type_revision), ("environment", scope.environment))):
            return []
        principal = ("user" if scope.session_hash else "alert", scope.actor_id, scope.session_hash,
                     None if scope.session_hash else investigation_id)
        result = []
        for fact_id in values:
            row = ToolFacts._payload_in(conn, session["id"], fact_id, now)
            if (row is None or not row["input_bound"] or row["issuing_input_id"] != input_id
                    or tuple(row[key] for key in ("principal_kind", "actor_id", "session_hash", "alert_investigation_id")) != principal
                    or row["payload_json"] is None):
                continue
            registration = ToolRegistry.get_in(conn, row["tool_revision"])
            if (registration["state"] != "enabled" or registration["risk"] != "read"
                    or scope.resource_type_revision not in registration["resource_types"]):
                continue
            fact = json.loads(row["payload_json"], object_pairs_hook=_unique_object)
            observed = "query_type" in fact
            if observed:
                source = {"prometheus.metric.v1": "prometheus", "loki.logs.v1": "loki"}.get(fact["query_type"])
                bindings = json.loads(row["provider_bindings_json"])
                binding = bindings.get(row["tool_revision"])
                if (source is None or observation_source(row["tool_revision"]) != source or binding is None
                        or any(fact["source"][key] != binding.get(key) for key in (
                            "integration_id", "integration_revision", "capability_version"))
                        or MCPRegistry.accepted_binding_denial_in(conn, binding=binding,
                            target={"resource_type": scope.resource_type_revision, "identity": dict(scope.identity)})):
                    continue
            elif fact["tool_revision"] != row["tool_revision"]:
                continue
            wrapper = "DshAcceptedObservabilityFact" if observed else "DshAcceptedFact"
            result.append(validate(wrapper, {"tool_revision": row["tool_revision"],
                "fact": fact, "display": registration["display"]}))
        return result

    @staticmethod
    def _payload_in(conn, session_id, fact_id, now):
        return conn.execute("""SELECT g.issuing_input_id,g.session_hash,g.provider_bindings_json,a.input_bound,
            a.principal_kind,a.actor_id,a.alert_investigation_id,p.payload_json,p.tool_revision
            FROM tool_calls c JOIN tool_grants g ON g.id=c.tool_grant_id
            JOIN tool_grant_authorizations a ON a.grant_id=g.id
            LEFT JOIN tool_fact_payloads p ON p.tool_call_id=c.id AND p.fact_id=c.fact_id
                AND p.tool_revision=c.tool_revision AND (p.chat_expires_at IS NULL OR p.chat_expires_at>?)
            WHERE g.tool_session_id=? AND c.state='fetched' AND c.fact_id=?""",
            (now, session_id, fact_id)).fetchone()

    def _viewer_session_in(self, conn, context, principal, reference_input_id):
        session = conn.execute("SELECT * FROM tool_sessions WHERE context_kind=? AND context_id=?",
                               (context.context_kind, context.context_id)).fetchone()
        if session is None or context.actor_id != principal.actor_id or any(
                session[key] != getattr(context, key) for key in (
                    "native_id", "deployment_target_id", "binding_fingerprint")):
            return None
        try:
            if principal.kind not in {"user", "alert"}:
                return None
            bound = conn.execute("SELECT 1 FROM tool_grant_authorizations a JOIN tool_grants g ON g.id=a.grant_id "
                                 "WHERE g.tool_session_id=? AND a.input_bound=1", (session["id"],)).fetchone()
            identity = (principal.kind, principal.actor_id, principal.alert_investigation_id)
            fixed = tuple(session[key] for key in ("principal_kind", "actor_id", "alert_investigation_id"))
            # Retained unbound history keeps its original reader contract. Only
            # verified investigation inputs can change the reader's identity.
            binding = (self._check_context(conn, replace(context, input_operation_id=reference_input_id, principal=principal))
                       if context.context_kind == "investigation" and self._check_context is not None
                       and (bound or identity != fixed) else None)
            if binding is None:
                if bound:
                    return None
                binding = ToolContextBinding(principal.kind, principal.actor_id, principal.alert_investigation_id)
            if (binding.principal_kind, binding.actor_id, binding.alert_investigation_id) != fixed:
                return None
            self.context_metadata_in(conn, context.context_kind, context.context_id, principal.actor_id)
            scope = (self._authorization.authorize_session_hash_in(conn, principal.actor_id,
                        principal.session_hash, context.deployment_target_id) if principal.kind == "user" else
                     self._authorization.authorize_alert_read_in(conn, principal.alert_investigation_id))
            scope = self._authorization.revalidate_in(conn, scope)
            if (scope.actor_id != principal.actor_id or scope.deployment_target_id != context.deployment_target_id
                    or scope.binding_fingerprint != context.binding_fingerprint
                    or scope.resource_type_revision != session["resource_type_revision"]
                    or scope.environment != session["environment"]):
                return None
            if context.context_kind == "investigation" and principal.kind == "alert" and (
                    principal.alert_investigation_id != context.context_id):
                return None
        except (ResourceReadError, ToolAccessError):
            return None
        return session

    def historical_in(self, conn, *, context, fact_ids, principal, reference_input_id):
        """Explicit history: journal provenance survives payload retention, never fresh by default."""
        if reference_input_id is not None and (
                not isinstance(reference_input_id, str) or not 1 <= len(reference_input_id) <= 200):
            raise ValueError("Invalid reference input")
        result = {"facts": [], "fact_context": {"input_operation_id": reference_input_id, "references": []}}
        values = list(dict.fromkeys(value for value in fact_ids if isinstance(value, str)))
        session = self._viewer_session_in(conn, context, principal, reference_input_id) if values else None
        if session is None:
            return result
        for fact_id in values:
            row = self._payload_in(conn, session["id"], fact_id, self._clock())
            if row:
                origin = row["issuing_input_id"] or None
                if (context.context_kind == "investigation" and origin == reference_input_id
                        and (row["principal_kind"], row["actor_id"], row["session_hash"], row["alert_investigation_id"]) != (
                            principal.kind, principal.actor_id, principal.session_hash, principal.alert_investigation_id)):
                    continue
                fact = json.loads(row["payload_json"]) if row["payload_json"] else None
                if fact:
                    wrapper = "DshAcceptedObservabilityFact" if "query_type" in fact else "DshAcceptedFact"
                    result["facts"].append(validate(wrapper, {"tool_revision": row["tool_revision"], "fact": fact,
                        "display": ToolRegistry.get_in(conn, row["tool_revision"])["display"]}))
                result["fact_context"]["references"].append({
                    "fact_id": fact_id, "origin_input_id": origin,
                    "observed_at": fact["observed_at"] if fact else None,
                    "relation": ("unknown" if origin is None or reference_input_id is None else
                                 "same_input" if origin == reference_input_id else "historical"),
                })
        return result

    def purge_expired(self, now, *, limit):
        if (isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now)
                or type(limit) is not int or limit <= 0):
            raise ValueError("Invalid retention time or batch limit")
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return conn.execute("DELETE FROM tool_fact_payloads WHERE fact_id IN "
                "(SELECT fact_id FROM tool_fact_payloads WHERE chat_expires_at<=? "
                "ORDER BY chat_expires_at,fact_id LIMIT ?)", (now, limit)).rowcount
