"""Closed S6-1 wire DTOs; validation never grants execution authority.

JSON-suffixed fields contain parsed JSON, not serialized strings. Nullable
projection fields are explicit. Live identity/Authority, referenced records,
evidence verification and state transitions remain with their domain owners.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from fractions import Fraction

from .dsh import DshContractError, canonical_json, validate_json_value
from .dsh_tool_proxy import RFC3339_TIME

AUTOMATION_EXECUTION_AVAILABLE = False


def _text(maximum=200):
    return {"type": "string", "minLength": 1, "maxLength": maximum, "pattern": r"[\s\S]*\S[\s\S]*"}


def _object(properties):
    return {"type": "object", "additionalProperties": False,
            "required": list(properties), "properties": properties}


def _array(items, minimum=1, maximum=100):
    return {"type": "array", "items": items, "minItems": minimum,
            "maxItems": maximum, "uniqueItems": True}


def _nullable(schema):
    return {"oneOf": [schema, {"type": "null"}]}


def _int(minimum=1, maximum=2147483647):
    return {"type": "integer", "minimum": minimum, "maximum": maximum}


_TEXT = _text()
_HASH = {**_text(64), "pattern": "^[0-9a-f]{64}$"}
_TIME = {**RFC3339_TIME, "x-dsh-allow-offset": False}
_ENV = {"enum": ["prod", "staging", "dev", "test"]}
_REVISION = {**_TEXT, "pattern": r"^[a-z][a-z0-9_.]*@[1-9][0-9]*$"}
_EMPTY = _object({})
_REFS = _array(_TEXT)
_JSON = {}  # Condition values/arguments use registered schemas in Policies.
_IDENTITY = _object({"cluster_id": _text(4096), "namespace": _text(4096),
                     "workload_kind": {"const": "Deployment"}, "workload_name": _text(4096)})
_SELECTOR = _object({
    "resource_type": {"const": "k8s.deployment@1"}, "environment": _ENV,
    "match": _object({**_IDENTITY["properties"], "workload_name": {"type": "null"}}),
})
_PRECONDITIONS = _object({"uid": _TEXT, "paused": {"const": False},
                          "min_replicas": _int(), "rollout_settled": {"const": True}})
_FROZEN = _object({
    "schema": {"const": "governed_frozen_action.v1"}, "execution_id": _TEXT,
    "action_revision": {"const": "k8s_deployment_restart@1"},
    "provider": _object({"kind": {"const": "builtin"},
                         "adapter": {"const": "k8s.deployment_restart"}, "adapter_version": {"const": 1}}),
    "resource_type_revision": {"const": "k8s.deployment@1"},
    "target": _object({"target_id": _TEXT, "identity": _IDENTITY,
                       "anchor": _object({"metadata": _object({"uid": _TEXT})})}),
    "binding_fingerprint": _HASH, "environment": _ENV, "arguments": _EMPTY,
    "preconditions": _PRECONDITIONS, "execution_timeout_seconds": _int(300, 1800),
})
_PREFLIGHT = _object({
    "schema": {"const": "governed_preflight_fact.v1"}, "fact_id": _TEXT, "command_ref": _TEXT,
    "target_id": _TEXT, "resource_type_revision": {"const": "k8s.deployment@1"},
    "identity": _IDENTITY, "environment": _ENV, "binding_fingerprint": _HASH,
    "observed_at": _TIME, "gaps": _array(_TEXT, 0),
    "data": _object({"uid": _TEXT, "resource_version": _TEXT, "generation": _int(0),
                     "observed_generation": _int(0), "paused": {"type": "boolean"},
                     **{key: _int(0) for key in ("desired_replicas", "updated_replicas", "ready_replicas",
                                               "available_replicas", "unavailable_replicas")}}),
})
_POLICY_CONTENT = _object({
    "action": _object({"tool_revision": {"const": "k8s_deployment_restart@1"}, "arguments": _EMPTY}),
    "target_selector": _SELECTOR,
    "trigger": _object({"alert_sources": _array(_object({"source_id": _TEXT, "auth_revision": _int()})),
                        "alertnames": _array(_TEXT, 1, 10), "service_ids": _array(_TEXT, 0)}),
    "conditions": _array(_object({
        "evidence": _object({"tool_revision": _REVISION,
                             "arguments": {"type": "object", "additionalProperties": True}}),
        "path": {**_text(1000), "pattern": r"^data\.[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*$"},
        "op": {"enum": ["eq", "ne", "gt", "lt", "in"]}, "value": _JSON,
    }), 1, 8),
    "evidence_max_age_seconds": _int(30, 300),
    "limits": _object({"per_resource": _object({"max": _int(1, 1), "window_seconds": _int(1800)}),
                       "per_policy": _object({"max": _int(1, 3), "window_seconds": _int(3600)}),
                       "failure_budget": _int(1, 1)}),
    "valid_from": _TIME, "expires_at": _TIME,
})
# service_ids is the sole optional content key; absence is preserved in the hash.
_POLICY_CONTENT["properties"]["trigger"]["required"].remove("service_ids")
_POLICY_REF = {"policy_id": _TEXT, "policy_revision": _int(), "policy_approval_id": _TEXT}
_RA_REF = {"recommended_action_id": _TEXT, "recommended_action_version": _int(),
           "evidence_gate_revision": _int(), "evidence_refs_json": _REFS}
_ACTOR = {"actor_type": {"enum": ["user", "system"]}, "actor_id": _nullable(_TEXT)}
_USER_ACTION = {"fresh_auth_ref": _TEXT, "reason": _text(1000), "idempotency_key": _TEXT}
_CURRENT_AUTHORITY = {"current_environment": _ENV, "authority_ids_json": _REFS}
_STATUSES = ["reserved", "dispatched", "started", "succeeded", "failed", "rejected",
             "post_check_failed", "unknown_outcome", "effect_observed", "revoked", "cancelled", "expired"]
_STATUS = {"enum": _STATUSES}
_FAILURES = {"enum": ["failed", "rejected", "post_check_failed", "unknown_outcome"]}
_CESSATION = _object({
    "status": {"enum": ["proven", "unproven"]}, "execution_id": _TEXT, "grant_id": _TEXT,
    "command_id": _TEXT, "action_hash": _HASH, "executor_id": _TEXT,
    "verified_at": _nullable(_TIME), "proof_refs": _array(_TEXT, 0), "summary": _text(4000),
    "basis": {"enum": [None, "durable_terminal", "independent_shutdown"]},
})
SCHEMAS = {
    "GovernedFrozenAction": _FROZEN,
    "GovernedPreflightFact": _PREFLIGHT,
    "RemediationPolicyContent": _POLICY_CONTENT,
    "RemediationPolicyRevision": _object({
        "policy_id": _TEXT, "revision": _int(), "content_json": _POLICY_CONTENT,
        "content_hash": _HASH, "created_by": _TEXT, "fresh_auth_ref": _TEXT,
        "reason": _text(1000), "created_at": _TIME,
    }),
    "RemediationPolicyEvent": _object({
        "policy_id": _TEXT, "seq": _int(), "state": {"enum": ["draft", "enabled", "disabled", "revoked"]},
        "revision": _int(), **_ACTOR, "fresh_auth_ref": _nullable(_TEXT),
        "reason": _text(1000), "created_at": _TIME,
    }),
    "RemediationPolicyApproval": _object({
        "id": _TEXT, "policy_id": _TEXT, "revision": _int(), "content_hash": _HASH,
        "approver_id": _TEXT, "authority_ids_json": _REFS, **_USER_ACTION,
        "approved_at": _TIME, "valid_from": _TIME, "expires_at": _TIME,
        "revoked_at": _nullable(_TIME), "revoked_by": _nullable(_TEXT), "revoke_reason": _nullable(_text(1000)),
    }),
    "GovernedApproval": _object({
        "id": _TEXT, "execution_id": _TEXT, "approval_source": {"const": "preapproved_policy"},
        **_POLICY_REF, "approver_id": _TEXT, "approver_authority_ids_json": _REFS,
        "initiator_type": {"enum": ["alert", "user"]}, "initiator_id": _TEXT,
        "initiator_user_id": _nullable(_TEXT), "action_hash": _HASH, "trigger_key": _HASH,
        "created_at": _TIME, **_RA_REF, "policy_content_hash": _HASH,
    }),
    "GovernedExecution": _object({
        "id": _TEXT, "approval_id": _TEXT, "resource_key": _HASH, "target_id": _TEXT,
        "incident_id": _TEXT, "incident_cycle": _int(), "investigation_id": _TEXT, **_RA_REF,
        "preflight_fact_ref": _TEXT, "frozen_action_json": _FROZEN, "action_hash": _HASH,
        **_POLICY_REF, "connector_id": _TEXT, "command_id": _nullable(_TEXT), "status": _STATUS,
        "seq": _int(), "reserved_at": _TIME, "dispatched_at": _nullable(_TIME), "started_at": _nullable(_TIME),
        "execution_expires_at": _nullable(_TIME), "quota_anchor_at": _TIME,
        "slot_released_at": _nullable(_TIME), "disposition_id": _nullable(_TEXT),
    }),
    "GovernedGrant": _object({
        "id": _TEXT, "execution_id": _TEXT, "approval_id": _TEXT, "action_hash": _HASH,
        "connector_id": _TEXT, "cluster_id": _TEXT, "issued_at": _TIME, "expires_at": _TIME,
        "consumed_at": _nullable(_TIME), "revoked_at": _nullable(_TIME), "revoke_reason": _nullable(_text(1000)),
    }),
    "GovernedEvent": _object({
        "execution_id": _TEXT, "seq": _int(), "event_type": _TEXT,
        "before_status": _nullable(_STATUS), "after_status": _STATUS, "request_id": _TEXT,
        **_ACTOR, "reason": _text(1000), "created_at": _TIME,
        "refs_json": _object({**_RA_REF, **_POLICY_REF, "grant_id": _nullable(_TEXT),
                              "command_id": _nullable(_TEXT), "lease_id": _nullable(_TEXT), "action_hash": _HASH,
                              **_CURRENT_AUTHORITY, "preflight_fact_ref": _TEXT,
                              "post_check_refs": _array(_TEXT, 0), "disposition_ref": _nullable(_TEXT),
                              "denial_reason": _nullable(_TEXT)}),
    }),
    "ResourceFreeze": _object({
        "id": _TEXT, "resource_key": _HASH, "execution_id": _TEXT, "reason": _FAILURES,
        "created_at": _TIME, "released_at": _nullable(_TIME), "released_by": _nullable(_TEXT),
        "fresh_auth_ref": _nullable(_TEXT), "release_reason": _nullable(_text(1000)),
        "idempotency_key": _nullable(_TEXT),
    }),
    "OutcomeCheck": _object({
        "id": _TEXT, "execution_id": _TEXT, "action_hash": _HASH, "command_id": _TEXT,
        "checked_by": _TEXT, **_CURRENT_AUTHORITY, "observed_at": _TIME,
        "command_receipt_ref": _nullable(_TEXT), "fact_refs_json": _array(_TEXT, 0),
        "effect": {"enum": ["unknown", "observed"]}, "cessation_json": _CESSATION, "content_hash": _HASH,
    }),
    "OutcomeDisposition": _object({
        "id": _TEXT, "execution_id": _TEXT, "outcome_check_id": _TEXT, "outcome_check_hash": _HASH,
        "actor_id": _TEXT, **_CURRENT_AUTHORITY, **_USER_ACTION, "accepted_at": _TIME,
        "cessation_proof_refs_json": _REFS, "disposition": {"const": "accepted_reconciled"},
    }),
    "ManualDispositionGate": _object({
        "id": _TEXT, "resource_key": _HASH, "failed_execution_id": _TEXT, "opened_at": _TIME,
        "reason": _FAILURES, "resolved_at": _nullable(_TIME), "resolved_by": _nullable(_TEXT),
        "fresh_auth_ref": _nullable(_TEXT), "authority_ids_json": _nullable(_REFS),
        "current_environment": _nullable(_ENV), "new_approval_ref": _nullable(_TEXT),
        "completed_disposition_ref": _nullable(_TEXT), "immutable_refs_hash": _nullable(_HASH),
        "resolution_reason": _nullable(_text(1000)), "idempotency_key": _nullable(_TEXT),
    }),
}


def _require(condition):
    if not condition:
        raise DshContractError("Inconsistent governed action DTO")


def _representations(schema, value):
    # The shared JSON-value validator accepts 1.0 as an integer. These wire
    # DTOs, like dsh named DTOs, require the integer representation itself.
    _require(type(value) in {dict, list, str, int, float, bool, type(None)})
    if value is None:
        return
    if "oneOf" in schema:
        return _representations(schema["oneOf"][0], value)
    if schema.get("type") == "integer":
        _require(type(value) is int)
    if "const" in schema:
        _require(type(value) is type(schema["const"]))
    if isinstance(value, dict):
        _require(all(type(key) is str for key in value))
        for key, child in value.items():
            _representations(schema.get("properties", {}).get(key, {}), child)
    elif isinstance(value, list):
        for child in value:
            _representations(schema.get("items", {}), child)


def _at(value):
    # The shared schema has already validated the calendar and zero UTC offset.
    # Preserve every accepted fractional digit, including beyond microseconds.
    utc = value[:-1] if value.endswith("Z") else value[:-6]
    whole, _, fraction = utc.partition(".")
    instant = datetime.fromisoformat(whole)
    seconds = instant.toordinal() * 86400 + instant.hour * 3600 + instant.minute * 60 + instant.second
    return seconds + Fraction(int(fraction or "0"), 10 ** len(fraction))


def _digest(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _group(value, fields):
    present = [value[key] is not None for key in fields]
    _require(all(present) or not any(present))
    return all(present)


def _identity(value):
    _require(value["namespace"] not in {"kube-system", "kube-public", "kube-node-lease"})
    _require(all("*" not in item and item == item.strip() for item in value.values() if isinstance(item, str)))


def _semantics(name, value):
    if name == "GovernedFrozenAction":
        _identity(value["target"]["identity"])
        _require(value["preconditions"]["uid"] == value["target"]["anchor"]["metadata"]["uid"])
    elif name == "GovernedPreflightFact":
        _identity(value["identity"])
    elif name == "RemediationPolicyContent":
        _identity(value["target_selector"]["match"])
        _require(all("*" not in name for name in value["trigger"]["alertnames"]))
        _require(0 < _at(value["expires_at"]) - _at(value["valid_from"]) <= 30 * 86400)
        for condition in value["conditions"]:
            if condition["op"] in {"gt", "lt"}:
                _require(type(condition["value"]) in {int, float})
            if condition["op"] == "in":
                _require(type(condition["value"]) is list and bool(condition["value"]))
        sources = [source["source_id"] for source in value["trigger"]["alert_sources"]]
        _require(len(sources) == len(set(sources)))
    elif name == "RemediationPolicyRevision":
        validate("RemediationPolicyContent", value["content_json"])
        _require(value["content_hash"] == _digest(value["content_json"]))
    elif name == "RemediationPolicyApproval":
        _require(0 < _at(value["expires_at"]) - _at(value["valid_from"]) <= 30 * 86400)
        _require(_at(value["approved_at"]) < _at(value["expires_at"]))
        if _group(value, ("revoked_at", "revoked_by", "revoke_reason")):
            _require(_at(value["revoked_at"]) >= _at(value["approved_at"]))
    elif name in {"RemediationPolicyEvent", "GovernedEvent"}:
        _require((value["actor_type"] == "user") == (value["actor_id"] is not None))
        if name == "RemediationPolicyEvent":
            _require((value["actor_type"] == "user") == (value["fresh_auth_ref"] is not None))
            if value["actor_type"] == "system":
                _require(value["state"] == "disabled" and value["reason"] == "failure_budget_exhausted")
        elif value["event_type"] in {"approved", "outcome_accepted", "freeze_released", "manual_gate_resolved"}:
            _require(value["actor_type"] == "user")
    elif name == "GovernedApproval":
        _require((value["initiator_type"] == "user") == (value["initiator_user_id"] is not None))
        if value["initiator_type"] == "user":
            _require(value["initiator_id"] == value["initiator_user_id"])
    elif name == "GovernedExecution":
        frozen = validate_frozen_action(value["frozen_action_json"])
        _require(value["id"] == frozen["execution_id"] and value["target_id"] == frozen["target"]["target_id"])
        _require(value["action_hash"] == action_hash(frozen))
        identity = frozen["target"]["identity"]
        _require(value["resource_key"] == _digest({"resource_type": "k8s.deployment", "identity": identity}))
        _require(_at(value["quota_anchor_at"]) >= _at(value["reserved_at"]))
        if _group(value, ("command_id", "dispatched_at")):
            _require(_at(value["dispatched_at"]) >= _at(value["reserved_at"]))
            _require(_at(value["quota_anchor_at"]) >= _at(value["dispatched_at"]))
        if _group(value, ("started_at", "execution_expires_at")):
            _require(value["dispatched_at"] is not None)
            _require(_at(value["started_at"]) >= _at(value["dispatched_at"]))
            _require(_at(value["execution_expires_at"]) - _at(value["started_at"]) == frozen["execution_timeout_seconds"])
            _require(_at(value["quota_anchor_at"]) >= _at(value["started_at"]))
        if value["status"] in {"dispatched", "started", "succeeded", "post_check_failed", "unknown_outcome", "effect_observed"}:
            _require(value["dispatched_at"] is not None)
        if value["status"] in {"started", "succeeded", "post_check_failed", "unknown_outcome", "effect_observed"}:
            _require(value["started_at"] is not None)
        if value["status"] in {"reserved", "revoked", "cancelled", "expired"}:
            _require(value["dispatched_at"] is None and value["started_at"] is None)
        if value["disposition_id"] is not None:
            _require(value["slot_released_at"] is not None)
        if value["slot_released_at"] is not None:
            _require(value["status"] not in {"reserved", "dispatched", "started"})
            _require(_at(value["reserved_at"]) <= _at(value["slot_released_at"]) <= _at(value["quota_anchor_at"]))
            if value["status"] in {"unknown_outcome", "effect_observed"}:
                _require(value["disposition_id"] is not None)
    elif name == "GovernedGrant":
        _require(_at(value["expires_at"]) - _at(value["issued_at"]) == 60)
        _require(not (value["consumed_at"] is not None and value["revoked_at"] is not None))
        _group(value, ("revoked_at", "revoke_reason"))
        if value["consumed_at"] is not None:
            _require(_at(value["issued_at"]) <= _at(value["consumed_at"]) < _at(value["expires_at"]))
        if value["revoked_at"] is not None:
            _require(_at(value["revoked_at"]) >= _at(value["issued_at"]))
    elif name == "ResourceFreeze":
        if _group(value, ("released_at", "released_by", "fresh_auth_ref", "release_reason", "idempotency_key")):
            _require(_at(value["released_at"]) >= _at(value["created_at"]))
    elif name == "OutcomeCheck":
        cessation = value["cessation_json"]
        _require(value["effect"] != "observed" or bool(value["fact_refs_json"]))
        _require(all(cessation[key] == value[key] for key in ("execution_id", "command_id", "action_hash")))
        if cessation["status"] == "proven":
            _require(bool(cessation["proof_refs"]) and cessation["basis"] is not None and cessation["verified_at"] is not None)
            _require(_at(cessation["verified_at"]) <= _at(value["observed_at"]))
            if cessation["basis"] == "durable_terminal":
                _require(value["command_receipt_ref"] is not None)
        else:
            _require(cessation["basis"] is None and cessation["verified_at"] is None and not cessation["proof_refs"])
        _require(value["content_hash"] == _digest({key: item for key, item in value.items() if key != "content_hash"}))
    elif name == "ManualDispositionGate":
        if _group(value, ("resolved_at", "resolved_by", "fresh_auth_ref", "authority_ids_json", "current_environment",
                          "new_approval_ref", "completed_disposition_ref", "immutable_refs_hash", "resolution_reason", "idempotency_key")):
            _require(_at(value["resolved_at"]) >= _at(value["opened_at"]))
            _require(value["new_approval_ref"] != value["completed_disposition_ref"])


def validate(name: str, value: object) -> dict:
    """Validate a closed DTO without defaults, dropped fields or live I/O.

    Record references and claimed proof metadata are syntax, not verified
    evidence or authority. Owners must check their immutable referents.
    """
    try:
        schema = SCHEMAS[name]
        validate_json_value(schema, value)
        _representations(schema, value)
        _semantics(name, value)
        return value
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise DshContractError(f"Invalid {name}") from exc


def validate_frozen_action(value: object) -> dict:
    """Validate the complete first builtin frozen action, including its UID."""
    return validate("GovernedFrozenAction", value)


def action_hash(value: object) -> str:
    """Hash validated contract bytes; never trust a caller-supplied digest."""
    return _digest(validate_frozen_action(value))
