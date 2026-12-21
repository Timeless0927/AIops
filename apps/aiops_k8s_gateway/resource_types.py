"""Immutable resource-type registrations and their governed lifecycle."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from string import Formatter

from aiops.contracts.dsh import canonical_json
from . import resource_types_schema  # noqa: F401 - registers this owner's schema
from .gateway_audit import insert_admin_audit
from .gateway_db import GatewayDatabase


class ResourceTypeError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ResourceTypes:
    """Own registration validation, immutable revisions and append-only events."""

    def __init__(self, database: GatewayDatabase | Path | str, *, clock: Callable[[], float] = time.time) -> None:
        self._database = database if isinstance(database, GatewayDatabase) else GatewayDatabase(database)
        self._clock = clock

    def list(self, *, enabled_only: bool = False) -> list[dict]:
        with self._database.connect() as conn:
            values = self.list_in(conn)
            return [value for value in values if not enabled_only or value["state"] == "enabled"]

    @staticmethod
    def list_in(conn: sqlite3.Connection) -> list[dict]:
        return [ResourceTypes.get_in(conn, row[0]) for row in conn.execute(
            "SELECT type_revision FROM resource_types ORDER BY type_id,version")]

    def get(self, type_revision: str) -> dict:
        with self._database.connect() as conn:
            return self.get_in(conn, type_revision)

    @staticmethod
    def get_in(conn: sqlite3.Connection, type_revision: str) -> dict:
        row = conn.execute("SELECT * FROM resource_types WHERE type_revision=?", (type_revision,)).fetchone()
        if row is None:
            raise ResourceTypeError("resource_type_not_found", "Resource type revision not found")
        result = dict(row)
        for name in ("identity_schema", "identity_key", "fingerprint_fields", "display"):
            result[name] = json.loads(result.pop(name + "_json"))
        events = [dict(event) for event in conn.execute(
            "SELECT seq,state,actor_id,fresh_auth_ref,reason,created_at FROM resource_type_events "
            "WHERE type_revision=? ORDER BY seq", (type_revision,))]
        return {**result, "state": events[-1]["state"] if events else None,
                "seq": events[-1]["seq"] if events else 0, "events": events}

    def register(self, *, specification: object, actor_id: str, fresh_auth_ref: str,
                 reason: str, request_id: str) -> dict:
        content = _specification(specification)
        actor, fresh, why, request = _credentials(actor_id, fresh_auth_ref, reason, request_id)
        revision = f"{content['type_id']}@{content['version']}"
        now = self._clock()
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            columns = ("type_id", "version", "location", "discovery", "environment_source",
                       "identity_schema", "identity_key", "fingerprint_projection", "fingerprint_fields",
                       "instance_anchor", "display")
            json_fields = {"identity_schema", "identity_key", "fingerprint_fields", "display"}
            values = [canonical_json(content[key]).decode() if key in json_fields else content[key] for key in columns]
            names = [key + "_json" if key in json_fields else key for key in columns]
            try:
                conn.execute(f"INSERT INTO resource_types (type_revision,{','.join(names)},created_by,created_at) "
                             f"VALUES ({','.join('?' for _ in range(len(values) + 3))})",
                             (revision, *values, actor, now))
            except sqlite3.IntegrityError as exc:
                raise ResourceTypeError("resource_type_conflict", "Resource type revision already exists") from exc
            conn.execute("INSERT INTO resource_type_events VALUES (?,1,'draft',?,?,?,?)",
                         (revision, actor, fresh, why, now))
            result = self.get_in(conn, revision)
            _audit(conn, self._clock, actor, revision, "register", why, request, None, result)
        return result

    def transition(self, type_revision: str, *, state: object, expected_seq: object, actor_id: str,
                   fresh_auth_ref: str, reason: str, request_id: str) -> dict:
        actor, fresh, why, request = _credentials(actor_id, fresh_auth_ref, reason, request_id)
        if type(expected_seq) is not int or expected_seq < 1 or state not in ("approved", "enabled", "disabled", "revoked"):
            raise ResourceTypeError("invalid_request", "Invalid resource type transition")
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            before = self.get_in(conn, type_revision)
            if before["seq"] != expected_seq:
                raise ResourceTypeError("resource_type_conflict", "Resource type state changed")
            allowed = {"draft": {"approved", "revoked"}, "approved": {"enabled", "revoked"},
                       "enabled": {"disabled", "revoked"}, "disabled": {"enabled", "revoked"}, "revoked": set()}
            if state not in allowed.get(before["state"], set()):
                raise ResourceTypeError("invalid_transition", "Resource type state transition is not allowed")
            if state == "approved" and fresh == before["events"][0]["fresh_auth_ref"]:
                raise ResourceTypeError("fresh_auth_required", "Approval requires a separate fresh authentication")
            conn.execute("INSERT INTO resource_type_events VALUES (?,?,?,?,?,?,?)",
                         (type_revision, expected_seq + 1, state, actor, fresh, why, self._clock()))
            result = self.get_in(conn, type_revision)
            _audit(conn, self._clock, actor, type_revision, str(state), why, request, before, result)
        return result

    @staticmethod
    def validate_identity(registration: dict, identity: object) -> dict[str, str]:
        return ResourceTypes.validate_match(registration, identity, wildcards=False)

    @staticmethod
    def validate_match(registration: dict, identity: object, *, wildcards: bool = True) -> dict:
        """Validate exact registered keys and schema values; only selectors allow null."""
        schema = registration["identity_schema"]
        if not isinstance(identity, dict) or set(identity) != set(registration["identity_key"]):
            raise ResourceTypeError("invalid_identity", "Identity keys must exactly match the registration")
        for key, value in identity.items():
            if wildcards and value is None:
                continue
            rule = schema["properties"][key]
            if (not isinstance(value, str) or not value.strip()
                    or len(value) < rule.get("minLength", 1) or len(value) > rule.get("maxLength", 4096)
                    or "const" in rule and value != rule["const"]
                    or "enum" in rule and value not in rule["enum"]
                    or "pattern" in rule and re.search(rule["pattern"], value) is None):
                raise ResourceTypeError("invalid_identity", f"Invalid identity field: {key}")
        return dict(identity)


def _audit(conn, clock, actor, revision, action, reason, request, before, after):
    insert_admin_audit(conn, actor_id=actor, target_type="resource-type", target_id=revision,
                       action=f"resource_type_{action}", reason=reason, before=before, after=after,
                       result="success", request_id=request, clock=clock)


def _text(value: object, name: str, limit: int = 500) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ResourceTypeError("invalid_request", f"Invalid {name}")
    return value


def _credentials(actor, fresh, reason, request):
    return (_text(actor, "actor_id"), _text(fresh, "fresh_auth_ref"),
            _text(reason, "reason", 1000), _text(request, "request_id"))


def _specification(value: object) -> dict:
    fields = {"type_id", "version", "location", "discovery", "environment_source", "identity_schema",
              "identity_key", "fingerprint_projection", "fingerprint_fields", "instance_anchor", "display"}
    if not isinstance(value, dict) or set(value) != fields:
        raise ResourceTypeError("invalid_resource_type", "Resource type fields are invalid")
    try:
        result = json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise ResourceTypeError("invalid_resource_type", "Resource type must be JSON") from exc
    if (not isinstance(result["type_id"], str)
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,199}", result["type_id"])
            or type(result["version"]) is not int or not 1 <= result["version"] <= 2147483647
            or result["location"] not in ("cluster", "provider")
            or result["discovery"] not in ("connector", "provider", "manual")
            or result["environment_source"] != ("cluster" if result["location"] == "cluster" else "binding")
            or result["fingerprint_projection"] != "baseline_v1" or result["fingerprint_fields"] != []):
        raise ResourceTypeError("invalid_resource_type", "Resource type governance fields are invalid")
    _identity_spec(result["identity_schema"], result["identity_key"])
    if result["instance_anchor"] is not None:
        _path(result["instance_anchor"])
    _display(result["display"], result["identity_key"])
    return result


def _identity_spec(schema: object, keys: object) -> None:
    if (not isinstance(keys, list) or not 1 <= len(keys) <= 20
            or any(not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", key) for key in keys)
            or len(set(keys)) != len(keys) or not isinstance(schema, dict)
            or set(schema) != {"type", "properties", "required", "additionalProperties"}
            or schema["type"] != "object" or schema["additionalProperties"] is not False
            or not isinstance(schema["properties"], dict) or set(schema["properties"]) != set(keys)
            or not isinstance(schema["required"], list) or schema["required"] != keys):
        raise ResourceTypeError("invalid_resource_type", "Identity schema must declare every ordered string key and close its object")
    for rule in schema["properties"].values():
        if (not isinstance(rule, dict) or not set(rule) <= {"type", "minLength", "maxLength", "const", "enum", "pattern"}
                or rule.get("type") != "string"
                or type(rule.get("minLength")) is not int or not 1 <= rule["minLength"] <= 4096
                or type(rule.get("maxLength", 4096)) is not int
                or not rule["minLength"] <= rule.get("maxLength", 4096) <= 4096):
            raise ResourceTypeError("invalid_resource_type", "Identity fields must be bounded nonempty strings")
        if "const" in rule:
            _text(rule["const"], "identity const", 4096)
        if "enum" in rule:
            values = rule["enum"]
            if not isinstance(values, list) or not 1 <= len(values) <= 100 or any(not isinstance(item, str) or not item for item in values):
                raise ResourceTypeError("invalid_resource_type", "Invalid identity enum")
            if len(set(values)) != len(values):
                raise ResourceTypeError("invalid_resource_type", "Duplicate identity enum")
        if "pattern" in rule:
            try:
                re.compile(_text(rule["pattern"], "identity pattern", 256))
            except re.error as exc:
                raise ResourceTypeError("invalid_resource_type", "Invalid identity pattern") from exc


def _path(value: object) -> str:
    text = _text(value, "path", 400)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,5}", text):
        raise ResourceTypeError("invalid_resource_type", "Only bounded property paths are allowed")
    return text


def _display(value: object, keys: list[str]) -> None:
    fields = {"label", "icon", "category", "title", "subtitle", "list_fields", "detail_fields"}
    if not isinstance(value, dict) or set(value) != fields or len(canonical_json(value)) > 8192:
        raise ResourceTypeError("invalid_resource_type", "Resource display must have valid fields and fit 8 KiB")
    for name in ("label", "category"):
        _text(value[name], name, 200)
    if value["icon"] not in ("server", "network", "database", "box", "cpu", "globe", "hard-drive"):
        raise ResourceTypeError("invalid_resource_type", "Unknown built-in icon")
    paths = {f"identity.{key}" for key in keys} | {"environment", "team_name", "service_name", "cluster_name"}
    for name in ("title", "subtitle"):
        template = _text(value[name], name, 2048)
        try:
            for _, field, spec, conversion in Formatter().parse(template):
                if field is not None and (_path(field) not in paths or spec or conversion):
                    raise ResourceTypeError("invalid_resource_type", "Display templates only accept known property paths")
        except ValueError as exc:
            raise ResourceTypeError("invalid_resource_type", "Invalid display template") from exc
    for name in ("list_fields", "detail_fields"):
        if not isinstance(value[name], list) or len(value[name]) > 20:
            raise ResourceTypeError("invalid_resource_type", "Resource cards allow at most 20 fields")
        for item in value[name]:
            if (not isinstance(item, dict) or set(item) != {"field", "label", "format"}
                    or _path(item["field"]) not in paths
                    or item["format"] not in ("text", "mono", "badge", "number", "bytes", "duration", "timestamp", "boolean")):
                raise ResourceTypeError("invalid_resource_type", "Invalid resource display field")
            _text(item["label"], "field label", 200)
