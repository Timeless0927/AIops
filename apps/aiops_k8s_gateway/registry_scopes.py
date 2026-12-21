"""Shared scope policy for Skill/MCP owners and their legacy boundaries."""
from __future__ import annotations

import json
import sqlite3

from .resource_scope import entries_cover_scope, entries_cover_target
from .resource_types import ResourceTypeError, ResourceTypes

_LEGACY_REVISION = "k8s.deployment@1"


class RegistryScopeError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def normalize_scopes_in(conn: sqlite3.Connection, *, scopes: object) -> list[dict]:
    entries = scopes
    registrations = {item["type_revision"]: item for item in ResourceTypes.list_in(conn)}
    keys = {revision: item["identity_key"] for revision, item in registrations.items()}
    if not isinstance(entries, list) or not entries:
        raise RegistryScopeError("invalid_scope", "At least one scope is required")
    for entry in entries:
        if not entries_cover_scope([entry], [entry], identity_keys=keys):
            raise RegistryScopeError("invalid_scope", "Scope must use an exact registered revision and all identity keys")
        try:
            ResourceTypes.validate_match(registrations[entry["resource_type"]], entry["match"])
        except ResourceTypeError as exc:
            raise RegistryScopeError("invalid_scope", str(exc)) from exc
    unique = {json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")): entry for entry in entries}
    return [unique[key] for key in sorted(unique)]


def entries_cover_selectors_in(conn: sqlite3.Connection, entries: object, selectors: object) -> bool:
    try:
        allowed = normalize_scopes_in(conn, scopes=entries)
        requested = normalize_scopes_in(conn, scopes=selectors)
    except RegistryScopeError:
        return False
    keys = {item["type_revision"]: item["identity_key"] for item in ResourceTypes.list_in(conn)}
    return entries_cover_scope(allowed, requested, identity_keys=keys)


def entries_cover_runtime_in(conn: sqlite3.Connection, entries: object, scope: object) -> bool:
    if not isinstance(scope, dict):
        return False
    if set(scope) == {"resource_type", "identity"}:
        if not isinstance(scope["resource_type"], str):
            return False
        try:
            allowed = normalize_scopes_in(conn, scopes=entries)
            registration = ResourceTypes.get_in(conn, scope["resource_type"])
            ResourceTypes.validate_identity(registration, scope["identity"])
        except (RegistryScopeError, ResourceTypeError, TypeError):
            return False
        return entries_cover_target(allowed, scope, identity_keys={registration["type_revision"]: registration["identity_key"]})
    if {"resource_type", "identity", "match", "scopes"} & set(scope):
        return False
    resources = scope.get("resources")
    if not isinstance(resources, list) or not resources:
        return False
    selectors = []
    for resource in resources:
        # Frozen Diagnosis resources/tool arguments carry additional context.
        # Never downgrade generic-looking data into this legacy adapter.
        if (not isinstance(resource, dict)
                or {"resource_type", "identity", "match", "scopes"} & set(resource)
                or not {"cluster_id", "namespace"} <= set(resource)
                or any(not isinstance(resource[key], str) or not resource[key]
                       for key in ("cluster_id", "namespace"))):
            return False
        selectors.append({"resource_type": _LEGACY_REVISION,
                          "match": {"cluster_id": resource["cluster_id"], "namespace": resource["namespace"],
                                    "workload_kind": None, "workload_name": None}})
    return entries_cover_selectors_in(conn, entries, selectors)
