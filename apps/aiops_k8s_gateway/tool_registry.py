"""Owner of immutable tool revisions, approval and append-only lifecycle."""
from __future__ import annotations

import copy
import json
import math
import re
import sqlite3
import time

from aiops.contracts.dsh import canonical_json, validate, validate_json_value
from . import tool_access_schema  # noqa: F401 - owner's preallocated migration
from . import governed_action_spec_schema  # noqa: F401 - Registry-owned metadata
from .gateway_audit import insert_admin_audit
from .gateway_db import GatewayDatabase
from .identity_administration import IdentityAdministration
from .resource_types import ResourceTypes, ResourceTypeError
from .tool_display_spec import validate_action_display, validate_fact_display


class ToolRegistryError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class ToolRegistry:
    def __init__(self, database, *, adapters, mcp, clock=time.time):
        self._database = database if isinstance(database, GatewayDatabase) else GatewayDatabase(database)
        self._adapters = dict(adapters)
        self._mcp = mcp
        self._clock = clock

    def list(self):
        with self._database.connect() as conn:
            return self.list_in(conn)

    @staticmethod
    def list_in(conn):
        return [ToolRegistry.get_in(conn, row[0]) for row in conn.execute(
            "SELECT tool_revision FROM tool_registrations ORDER BY tool_id,version")]

    def get(self, tool_revision):
        with self._database.connect() as conn:
            return self.get_in(conn, tool_revision)

    @staticmethod
    def get_in(conn, tool_revision):
        row = conn.execute("SELECT * FROM tool_registrations WHERE tool_revision=?", (tool_revision,)).fetchone()
        if row is None:
            raise ToolRegistryError("tool_not_found", "Tool revision not found")
        result = dict(row)
        for key in ("provider_ref", "input_schema", "input_limits", "output_schema",
                    "resource_types", "display", "action_display"):
            raw = result.pop(key + "_json")
            result[key] = json.loads(raw) if raw is not None else None
        spec = conn.execute("SELECT * FROM governed_action_specs WHERE tool_revision=?", (tool_revision,)).fetchone()
        if spec is not None:
            result["governed_action"] = {key: value for key, value in dict(spec).items() if key != "tool_revision"}
            result["governed_action"]["reversible"] = bool(result["governed_action"]["reversible"])
        events = [dict(row) for row in conn.execute(
            "SELECT seq,state,actor_id,fresh_auth_ref,reason,created_at FROM tool_registration_events "
            "WHERE tool_revision=? ORDER BY seq", (tool_revision,))]
        return {**result, "state": events[-1]["state"] if events else None,
                "seq": events[-1]["seq"] if events else 0, "events": events}

    def register(self, *, specification, session, reason, request_id):
        content = _specification(specification)
        governed = content.pop("governed_action", None)
        why, request = _text(reason, 1000), _text(request_id)
        revision = f"{content['tool_id']}@{content['version']}"
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            fresh = IdentityAdministration.require_admin_in(conn, session, now=self._clock())
            actor = session.actor.actor_id
            if conn.execute("SELECT 1 FROM tool_registrations WHERE tool_revision=?", (revision,)).fetchone():
                raise ToolRegistryError("tool_conflict", "Tool revision already exists")
            if content["risk"] == "mutate":
                self._governed_in(conn, content, governed)
            json_keys = {"provider_ref", "input_schema", "input_limits", "output_schema",
                         "resource_types", "display", "action_display"}
            names = [key + "_json" if key in json_keys else key for key in content]
            values = [canonical_json(value).decode() if key in json_keys and value is not None else value
                      for key, value in content.items()]
            conn.execute(f"INSERT INTO tool_registrations (tool_revision,{','.join(names)},created_by,created_at) "
                         f"VALUES ({','.join('?' for _ in range(len(values) + 3))})",
                         (revision, *values, actor, self._clock()))
            if governed is not None:
                columns = tuple(governed)
                conn.execute(f"INSERT INTO governed_action_specs (tool_revision,{','.join(columns)}) "
                             f"VALUES ({','.join('?' for _ in range(len(columns) + 1))})",
                             (revision, *(governed[key] for key in columns)))
            conn.execute("INSERT INTO tool_registration_events VALUES (?,1,'draft',?,?,?,?)",
                         (revision, actor, fresh, why, self._clock()))
            after = self.get_in(conn, revision)
            self._audit(conn, actor, revision, "register", why, request, None, after)
        return after

    def transition(self, tool_revision, *, state, expected_seq, session, reason, request_id):
        why, request = _text(reason, 1000), _text(request_id)
        if type(expected_seq) is not int or expected_seq < 1 or not isinstance(state, str):
            raise ToolRegistryError("invalid_request", "Invalid tool transition")
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            fresh = IdentityAdministration.require_admin_in(conn, session, now=self._clock())
            actor = session.actor.actor_id
            before = self.get_in(conn, tool_revision)
            if expected_seq != before["seq"]:
                raise ToolRegistryError("tool_conflict", "Tool state changed")
            allowed = {"draft": {"approved", "revoked"}, "approved": {"enabled", "revoked"},
                       "enabled": {"disabled", "revoked"}, "disabled": {"enabled", "revoked"}, "revoked": set()}
            if state not in allowed.get(before["state"], set()):
                raise ToolRegistryError("invalid_transition", "Tool transition is not allowed")
            ref = before["provider_ref"]
            adapter = self._adapters.get((ref.get("adapter"), ref.get("adapter_version")))
            if state == "enabled" and getattr(adapter, "outcome_for", None) is not None:
                raise ToolRegistryError("outcome_tool_not_grantable", "Outcome tools cannot enter Tool Access")
            if state == "approved":
                if fresh == before["events"][0]["fresh_auth_ref"]:
                    raise ToolRegistryError("fresh_auth_required", "Approval requires separate fresh authentication")
                self._approve_in(conn, before)
            conn.execute("INSERT INTO tool_registration_events VALUES (?,?,?,?,?,?,?)",
                         (tool_revision, expected_seq + 1, state, actor, fresh, why, self._clock()))
            after = self.get_in(conn, tool_revision)
            self._audit(conn, actor, tool_revision, state, why, request, before, after)
        return after

    def _approve_in(self, conn, content):
        if content["risk"] == "mutate":
            if content["provider_kind"] == "mcp":
                raise ToolRegistryError("mutation_transport_closed", "MCP mutation transport is closed")
            self._governed_in(conn, content, content.get("governed_action"))
        identities = set()
        for revision in content["resource_types"]:
            try:
                registration = ResourceTypes.get_in(conn, revision)
            except ResourceTypeError as exc:
                raise ToolRegistryError("invalid_tool", "Registered resource type is required") from exc
            if registration["state"] not in {"approved", "enabled", "disabled"}:
                raise ToolRegistryError("invalid_tool", "Resource type must be approved")
            identities.update(registration["identity_key"])
        _schema(content["input_schema"], forbidden=identities | {"target", "target_id", "identity"})
        _schema(content["output_schema"])
        merge_input_schema(content["input_schema"], content["input_limits"])
        validate_fact_display(content["display"], content["output_schema"])
        if content["action_display"] is not None:
            validate_action_display(content["action_display"], content["input_schema"])
        ref = content["provider_ref"]
        if content["provider_kind"] == "builtin":
            adapter = self._adapters.get((ref["adapter"], ref["adapter_version"]))
            if adapter is None or adapter.risk != content["risk"]:
                raise ToolRegistryError("invalid_provider", "Builtin adapter and risk must match")
        else:
            denial = self._mcp.registration_denial_in(conn, capability=ref["capability"],
                capability_version=ref["capability_version"], risk=content["risk"])
            if denial:
                raise ToolRegistryError(denial, "A matching verified Provider is required")

    def _governed_in(self, conn, content, specification):
        spec = _governed_spec(specification)
        ref = content["provider_ref"]
        adapter_key = (ref["adapter"], ref["adapter_version"])
        adapter = self._adapters.get(adapter_key)
        if (adapter is None or adapter.risk != "mutate"
                or set(getattr(adapter, "resource_types", ())) != set(content["resource_types"])
                or getattr(adapter, "preflight", None) != spec["preflight"]
                or getattr(adapter, "post_check", None) != spec["post_check"]):
            raise ToolRegistryError("invalid_provider", "Governed adapter description must match")
        schema = content["input_schema"]
        if (set(schema) - {"type", "properties", "required", "additionalProperties"}
                or schema.get("type") != "object" or schema.get("properties") != {}
                or schema.get("additionalProperties") is not False or schema.get("required", []) != []
                or content["input_limits"] not in (None, {})):
            raise ToolRegistryError("invalid_tool", "Governed action takes an empty closed object")
        try:
            outcome = self.get_in(conn, spec["outcome_query"])
        except ToolRegistryError as exc:
            raise ToolRegistryError("invalid_tool", "An approved matching outcome tool is required") from exc
        outcome_ref = outcome["provider_ref"]
        description = self._adapters.get((outcome_ref.get("adapter"), outcome_ref.get("adapter_version")))
        if (outcome["provider_kind"] != "builtin" or outcome["risk"] != "read" or outcome["state"] != "approved"
                or set(outcome["resource_types"]) != set(content["resource_types"])
                or getattr(description, "risk", None) != "read"
                or getattr(description, "outcome_for", None) != adapter_key):
            raise ToolRegistryError("invalid_tool", "An approved matching outcome tool is required")

    def _audit(self, conn, actor, revision, action, reason, request, before, after):
        insert_admin_audit(conn, actor_id=actor, target_type="tool-registration", target_id=revision,
            action=f"tool_{action}", reason=reason, before=before, after=after, result="success",
            request_id=request, clock=self._clock)


def _text(value, limit=512):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ToolRegistryError("invalid_request", "Invalid registration text")
    return value


def _specification(value):
    fields = {"tool_id", "version", "provider_kind", "provider_ref", "input_schema", "input_limits",
              "output_schema", "risk", "resource_types", "max_result_bytes", "timeout_seconds",
              "description", "display", "action_display", "governed_action"}
    try:
        if not isinstance(value, dict) or not fields - {"input_limits", "action_display", "governed_action"} <= set(value) <= fields:
            raise ValueError()
        content = json.loads(canonical_json(value))
        content.setdefault("input_limits", None)
        content.setdefault("action_display", None)
        if (not isinstance(content["tool_id"], str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", content["tool_id"])
                or type(content["version"]) is not int or content["version"] < 1
                or content["risk"] not in ("read", "mutate")
                or (content["risk"] == "mutate") != (content["action_display"] is not None)
                or type(content["max_result_bytes"]) is not int or not 1 <= content["max_result_bytes"] <= 65536
                or type(content["timeout_seconds"]) not in (int, float)
                or not 0 < content["timeout_seconds"] <= 12):
            raise ValueError()
        _text(content["description"])
        if (len(content["description"].encode()) > 512
                or re.search(r"[<>]|[a-z][a-z0-9+.-]*://", content["description"], re.I)):
            raise ValueError()
        for key in ("input_schema", "output_schema", "display"):
            if not isinstance(content[key], dict):
                raise ValueError()
        validate("DshFactDisplay", content["display"])
        if content["action_display"] is not None:
            validate("DshActionDisplay", content["action_display"])
        types = content["resource_types"]
        if not isinstance(types, list) or not types or any(not isinstance(item, str) for item in types) or len(set(types)) != len(types):
            raise ValueError()
        ref = content["provider_ref"]
        keys = {"builtin": ("adapter", "adapter_version"), "mcp": ("capability", "capability_version")}
        name, version = keys[content["provider_kind"]]
        if not isinstance(ref, dict) or set(ref) != {name, version}:
            raise ValueError()
        _text(ref[name], 200)
        if content["provider_kind"] == "builtin":
            if type(ref[version]) is not int or ref[version] < 1:
                raise ValueError()
        else:
            _text(ref[version], 200)
        if content["risk"] == "mutate":
            if content["provider_kind"] == "mcp":
                raise ToolRegistryError("mutation_transport_closed", "MCP mutation transport is closed")
            content["governed_action"] = _governed_spec(content.get("governed_action"))
        elif "governed_action" in content:
            raise ValueError()
        return content
    except ToolRegistryError as exc:
        if exc.code == "mutation_transport_closed":
            raise
        raise ToolRegistryError("invalid_tool", "Invalid tool registration") from exc
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        raise ToolRegistryError("invalid_tool", "Invalid tool registration") from exc


def _governed_spec(value):
    fields = {"idempotency", "outcome_query", "preflight", "post_check", "rollback",
              "reversible", "execution_timeout_seconds"}
    if (not isinstance(value, dict) or set(value) != fields
            or value["idempotency"] != "execution_id" or value["preflight"] != "server_dry_run"
            or value["post_check"] != "annotation_and_rollout" or value["rollback"] != "none"
            or value["reversible"] is not False
            or type(value["execution_timeout_seconds"]) is not int
            or not 300 <= value["execution_timeout_seconds"] <= 1800
            or not isinstance(value["outcome_query"], str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}@[1-9][0-9]*", value["outcome_query"])):
        raise ToolRegistryError("invalid_tool", "Invalid governed action specification")
    return value


def _schema(schema, *, forbidden=frozenset()):
    keywords = {"type", "oneOf", "properties", "required", "additionalProperties", "items",
                "enum", "const", "title", "description", "default", "examples"}
    if not isinstance(schema, dict) or not set(schema) <= keywords:
        raise ToolRegistryError("invalid_schema", "Unsupported schema keyword")
    kind = schema.get("type")
    types = [kind] if kind is not None else []
    for annotation in ("title", "description"):
        if annotation in schema and not isinstance(schema[annotation], str):
            raise ToolRegistryError("invalid_schema", "Invalid schema annotation")
    if not types and "oneOf" not in schema and set(schema) - {"title", "description", "default", "examples"}:
        raise ToolRegistryError("invalid_schema", "Schema constraints require a type")
    if any(not isinstance(item, str) or item not in {"object", "array", "string", "integer", "number", "boolean", "null"} for item in types):
        raise ToolRegistryError("invalid_schema", "Invalid schema type")
    if "object" in types or any(key in schema for key in ("properties", "required", "additionalProperties")):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if ("object" not in types or schema.get("additionalProperties") is not False
                or not isinstance(properties, dict) or set(properties) & forbidden
                or not isinstance(required, list) or any(not isinstance(key, str) for key in required)
                or len(set(required)) != len(required) or not set(required) <= set(properties)):
            raise ToolRegistryError("invalid_schema", "Object schema must close fields and avoid identity shadowing")
        for child in properties.values():
            _schema(child, forbidden=forbidden)
    if "items" in schema:
        if "array" not in types:
            raise ToolRegistryError("invalid_schema", "Items require an array")
        _schema(schema["items"], forbidden=forbidden)
    if "oneOf" in schema:
        if (not isinstance(schema["oneOf"], list) or len(schema["oneOf"]) < 2
                or set(schema) & {"type", "properties", "required", "additionalProperties", "items", "enum", "const"}):
            raise ToolRegistryError("invalid_schema", "Invalid oneOf")
        for child in schema["oneOf"]:
            _schema(child, forbidden=forbidden)
    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]):
        raise ToolRegistryError("invalid_schema", "Invalid enum")
    if "enum" in schema or "const" in schema:
        if kind not in {"string", "integer", "number", "boolean", "null"}:
            raise ToolRegistryError("invalid_schema", "Literal constraints require scalar types")
        literals = schema.get("enum", []) + ([schema["const"]] if "const" in schema else [])
        try:
            for literal in literals:
                validate_json_value({"type": kind}, literal)
            if "enum" in schema and "const" in schema:
                validate_json_value({"enum": schema["enum"]}, schema["const"])
        except ValueError as exc:
            raise ToolRegistryError("invalid_schema", "Literal value does not match its type") from exc


def merge_input_schema(schema: dict, limits: object) -> dict:
    """Validate an overlay tree and merge once for validate_json_value."""
    merged = copy.deepcopy(schema)
    if limits is None:
        return merged
    if not isinstance(limits, dict) or not set(limits) <= {"properties", "items", "pattern", "minLength",
            "maxLength", "minimum", "maximum", "minItems", "maxItems"}:
        raise ToolRegistryError("invalid_input_limits", "Invalid input limits keyword")
    for key, value in limits.items():
        if key == "properties":
            if ("properties" not in schema or not isinstance(value, dict)
                    or not set(value) <= set(schema["properties"])):
                raise ToolRegistryError("invalid_input_limits", "Input limits path is absent")
            for name, child in value.items():
                if child is None:
                    raise ToolRegistryError("invalid_input_limits", "Input limits nodes must be objects")
                merged["properties"][name] = merge_input_schema(schema["properties"][name], child)
        elif key == "items":
            if "items" not in schema or value is None:
                raise ToolRegistryError("invalid_input_limits", "Input limits items path is absent")
            merged[key] = merge_input_schema(schema[key], value)
        else:
            def kinds_in(node):
                if "oneOf" in node:
                    return set().union(*(kinds_in(child) for child in node["oneOf"]))
                return {node.get("type")}
            kinds = kinds_in(schema) - {"null"}
            expected = {"pattern": {"string"}, "minLength": {"string"}, "maxLength": {"string"},
                        "minimum": {"integer", "number"}, "maximum": {"integer", "number"},
                        "minItems": {"array"}, "maxItems": {"array"}}[key]
            if not kinds or not kinds <= expected:
                raise ToolRegistryError("invalid_input_limits", "Input limit does not match schema type")
            if key == "pattern":
                try:
                    re.compile(_text(value, 4096))
                except (ValueError, re.error) as exc:
                    raise ToolRegistryError("invalid_input_limits", "Invalid input pattern") from exc
            elif type(value) not in (int, float) or not math.isfinite(value) or (key not in {"minimum", "maximum"} and (type(value) is not int or value < 0)):
                raise ToolRegistryError("invalid_input_limits", "Invalid input limit value")
            merged[key] = value
    for low, high in (("minLength", "maxLength"), ("minimum", "maximum"), ("minItems", "maxItems")):
        if low in merged and high in merged and merged[low] > merged[high]:
            raise ToolRegistryError("invalid_input_limits", "Contradictory input limits")
    return merged


def validate_arguments(registration: dict, arguments: object) -> object:
    """Pure input validation shared with the later invocation owner."""
    return validate_json_value(merge_input_schema(registration["input_schema"],
                                                 registration["input_limits"]), arguments)
