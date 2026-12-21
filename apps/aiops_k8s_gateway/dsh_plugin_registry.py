"""Administrator governed catalog for DeepSeek Harness (dsh) plugins.

The registry deliberately stops at discovery and allow-listing.  It never runs
package lifecycle scripts or imports third-party code in the Gateway process.
An exact dsh package version becomes eligible for a later, isolated Runner only
after an administrator explicitly approves it.
"""

from __future__ import annotations

import json
import hashlib
import ipaddress
import os
import re
import sqlite3
import socket
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from urllib import request
from urllib.parse import urlparse

from .dsh_plugin_index import (
    DSHPluginRegistryError as DSHPluginRegistryError,  # noqa: PLC0414 - public re-export
    is_exact_version,
    normalize_source_url,
    sort_versions,
    parse_index as parse_index,  # noqa: PLC0414 - public re-export
)
from .gateway_audit import insert_admin_audit
from .gateway_db import GatewayDatabase, register_migrations
from . import dsh_plugin_registry_schema as _admission_schema  # noqa: F401 - register migration 60


JSON = dict[str, object]
_SCHEMA_VERSION = 56
_SCHEMA = """
CREATE TABLE dsh_plugin_sources (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    title TEXT,
    description TEXT,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    last_status TEXT NOT NULL DEFAULT 'never' CHECK (last_status IN ('never', 'ready', 'failed')),
    last_error TEXT,
    last_fetched_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE dsh_plugins (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES dsh_plugin_sources(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    title TEXT,
    description TEXT,
    author TEXT,
    homepage TEXT,
    repository_json TEXT CHECK (repository_json IS NULL OR json_valid(repository_json)),
    metadata_json TEXT NOT NULL CHECK (json_valid(metadata_json)),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (source_id, name)
);
CREATE INDEX dsh_plugins_by_name ON dsh_plugins(name);
CREATE TABLE dsh_plugin_versions (
    plugin_id TEXT NOT NULL REFERENCES dsh_plugins(id) ON DELETE CASCADE,
    version TEXT NOT NULL,
    publish_timestamp REAL NOT NULL,
    source_json TEXT NOT NULL CHECK (json_valid(source_json)),
    engines_json TEXT NOT NULL CHECK (json_valid(engines_json)),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (plugin_id, version)
);
CREATE TABLE dsh_plugin_approvals (
    plugin_id TEXT NOT NULL,
    version TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('approved', 'revoked')),
    actor_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (plugin_id, version),
    FOREIGN KEY (plugin_id, version) REFERENCES dsh_plugin_versions(plugin_id, version)
);
"""
register_migrations(((_SCHEMA_VERSION, _SCHEMA),))
register_migrations(((57, "ALTER TABLE dsh_plugins ADD COLUMN withdrawn INTEGER NOT NULL DEFAULT 0 CHECK (withdrawn IN (0, 1)); ALTER TABLE dsh_plugin_versions ADD COLUMN withdrawn INTEGER NOT NULL DEFAULT 0 CHECK (withdrawn IN (0, 1));"),))
register_migrations(((58, "ALTER TABLE dsh_plugin_versions ADD COLUMN revision_hash TEXT NOT NULL DEFAULT '';"),))

Fetcher = Callable[[str], bytes]


class DSHPluginRegistry:
    """Owns trusted dsh index sources, catalog snapshots and exact approvals."""

    def __init__(
        self,
        database: GatewayDatabase | Path | str,
        *,
        clock: Callable[[], float] = time.time,
        id_factory: Callable[[], str] | None = None,
        fetcher: Fetcher | None = None,
    ) -> None:
        self._database = database if isinstance(database, GatewayDatabase) else GatewayDatabase(database)
        self._clock = clock
        self._id_factory = id_factory or (lambda: f"dsh-source-{uuid.uuid4().hex}")
        self._fetcher = fetcher or _fetch_index

    @property
    def database(self) -> GatewayDatabase:
        return self._database

    def list_sources(self) -> list[JSON]:
        with self._database.connect() as conn:
            rows = conn.execute("SELECT * FROM dsh_plugin_sources ORDER BY created_at, id").fetchall()
        return [_source_projection(row) for row in rows]

    def add_source(self, *, url: object, actor_id: str, reason: str, request_id: str) -> JSON:
        normalized = normalize_source_url(url)
        now = self._clock()
        source_id = self._id_factory()
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO dsh_plugin_sources (id, url, enabled, created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
                    (source_id, normalized, now, now),
                )
            except sqlite3.IntegrityError as exc:
                raise DSHPluginRegistryError("source_conflict", "插件索引源已存在") from exc
            after = _source_projection(conn.execute("SELECT * FROM dsh_plugin_sources WHERE id = ?", (source_id,)).fetchone())
            _audit(conn, actor_id, "dsh_plugin_source", source_id, "dsh_plugin_source_add", reason, None, after, request_id)
            conn.commit()
        return after

    def refresh_source(self, source_id: str, *, actor_id: str, reason: str, request_id: str) -> JSON:
        with self._database.connect() as conn:
            source = _source(conn, source_id)
            before = _source_projection(source)
        if not bool(source["enabled"]):
            with self._database.connect() as conn:
                _audit(conn, actor_id, "dsh_plugin_source", source_id, "dsh_plugin_source_refresh", reason, before, before, request_id, result="rejected")
            raise DSHPluginRegistryError("source_disabled", "插件索引源已停用")
        try:
            document = parse_index(self._fetcher(str(source["url"])), index_url=str(source["url"]))
        except DSHPluginRegistryError as exc:
            now = self._clock()
            with self._database.connect() as conn:
                conn.execute(
                    "UPDATE dsh_plugin_sources SET last_status = 'failed', last_error = ?, last_fetched_at = ?, updated_at = ? WHERE id = ?",
                    (str(exc), now, now, source_id),
                )
                after = _source_projection(_source(conn, source_id))
                _audit(conn, actor_id, "dsh_plugin_source", source_id, "dsh_plugin_source_refresh", reason, before, after, request_id, result="rejected")
                conn.commit()
            raise
        now = self._clock()
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = _source(conn, source_id)
            previous_versions = {
                (str(row["plugin_id"]), str(row["version"])): row
                for row in conn.execute(
                    "SELECT v.plugin_id, v.version, v.revision_hash, v.withdrawn, g.generation AS admission_generation FROM dsh_plugin_versions v JOIN dsh_plugins p ON p.id = v.plugin_id LEFT JOIN dsh_plugin_admission_generations g ON g.plugin_id = v.plugin_id AND g.version = v.version WHERE p.source_id = ?",
                    (source_id,),
                ).fetchall()
            }
            previous_plugins = {
                str(row["id"]): row
                for row in conn.execute("SELECT * FROM dsh_plugins WHERE source_id = ?", (source_id,)).fetchall()
            }
            conn.execute(
                "UPDATE dsh_plugin_sources SET title = ?, description = ?, metadata_json = ?, last_status = 'ready', last_error = NULL, last_fetched_at = ?, updated_at = ? WHERE id = ?",
                (_localized_storage(document.get("title")), _localized_storage(document.get("description")), _canonical_json(document["metadata"]), now, now, source_id),
            )
            conn.execute("UPDATE dsh_plugins SET withdrawn = 1, updated_at = ? WHERE source_id = ?", (now, source_id))
            conn.execute("UPDATE dsh_plugin_versions SET withdrawn = 1, updated_at = ? WHERE plugin_id IN (SELECT id FROM dsh_plugins WHERE source_id = ?)", (now, source_id))
            for plugin in document["plugins"]:
                plugin_id = f"{source_id}:{plugin['name']}"
                plugin["index_metadata"] = document["metadata"]
                previous_plugin = previous_plugins.get(plugin_id)
                plugin_changed = previous_plugin is not None and (
                    bool(previous_plugin["withdrawn"])
                    or _plugin_metadata_fingerprint(previous_plugin) != _plugin_metadata_fingerprint(plugin)
                )
                conn.execute("UPDATE dsh_plugin_versions SET withdrawn = 1, updated_at = ? WHERE plugin_id = ?", (now, plugin_id))
                conn.execute(
                    "INSERT INTO dsh_plugins (id, source_id, name, title, description, author, homepage, repository_json, metadata_json, icon, index_metadata_json, withdrawn, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?) ON CONFLICT(source_id, name) DO UPDATE SET title = excluded.title, description = excluded.description, author = excluded.author, homepage = excluded.homepage, repository_json = excluded.repository_json, metadata_json = excluded.metadata_json, icon = excluded.icon, index_metadata_json = excluded.index_metadata_json, withdrawn = 0, updated_at = excluded.updated_at",
                    (
                        f"{source_id}:{plugin['name']}", source_id, plugin["name"],
                        _localized_storage(plugin.get("title")), _localized_storage(plugin.get("description")), plugin.get("author"), plugin.get("homepage"),
                        _json(plugin.get("repository")) if plugin.get("repository") is not None else None,
                        _json(plugin.get("metadata", {})), plugin.get("icon"), _canonical_json(document["metadata"]), now, now,
                    ),
                )
                for version in plugin["versions"]:
                    revision_hash = _revision_hash(version)
                    previous = previous_versions.get((plugin_id, str(version["version"])))
                    needs_review = previous is not None and (
                        str(previous["revision_hash"]) != revision_hash or bool(previous["withdrawn"]) or plugin_changed
                    )
                    conn.execute(
                        "INSERT INTO dsh_plugin_versions (plugin_id, version, publish_timestamp, source_json, engines_json, revision_hash, withdrawn, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?) ON CONFLICT(plugin_id, version) DO UPDATE SET publish_timestamp = excluded.publish_timestamp, source_json = excluded.source_json, engines_json = excluded.engines_json, revision_hash = excluded.revision_hash, withdrawn = 0, updated_at = excluded.updated_at",
                        (plugin_id, version["version"], version["publishTimestamp"], _json(version["source"]), _json(version.get("engines", {})), revision_hash, now, now),
                    )
                    if previous is not None and (
                        str(previous["revision_hash"]) != revision_hash or bool(previous["withdrawn"]) or plugin_changed
                    ):
                        _bump_generation(conn, plugin_id, str(version["version"]))
                    else:
                        _ensure_generation(conn, plugin_id, str(version["version"]))
                    if needs_review:
                        conn.execute(
                            "UPDATE dsh_plugin_approvals SET state = 'revoked', actor_id = 'system', reason = ?, updated_at = ? WHERE plugin_id = ? AND version = ? AND state = 'approved'",
                            ("索引版本来源或可见性发生变化，需重新审查", now, plugin_id, version["version"]),
                        )
            current_keys = {(f"{source_id}:{plugin['name']}", str(version["version"])) for plugin in document["plugins"] for version in plugin["versions"]}
            for key in set(previous_versions) - current_keys:
                _bump_generation(conn, key[0], key[1])
            after = _source_projection(_source(conn, source_id))
            _audit(conn, actor_id, "dsh_plugin_source", source_id, "dsh_plugin_source_refresh", reason, before, after, request_id)
            conn.commit()
        return after

    def set_source_enabled(self, source_id: str, *, enabled: bool, actor_id: str, reason: str, request_id: str) -> JSON:
        now = self._clock()
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            before = _source_projection(_source(conn, source_id))
            was_enabled = bool(before["enabled"])
            conn.execute("UPDATE dsh_plugin_sources SET enabled = ?, updated_at = ? WHERE id = ?", (int(enabled), now, source_id))
            if was_enabled != enabled:
                for row in conn.execute(
                    "SELECT v.plugin_id, v.version FROM dsh_plugin_versions v JOIN dsh_plugins p ON p.id = v.plugin_id WHERE p.source_id = ?",
                    (source_id,),
                ).fetchall():
                    _bump_generation(conn, str(row["plugin_id"]), str(row["version"]))
            after = _source_projection(_source(conn, source_id))
            _audit(conn, actor_id, "dsh_plugin_source", source_id, "dsh_plugin_source_enable" if enabled else "dsh_plugin_source_disable", reason, before, after, request_id)
            conn.commit()
        return after

    def list_plugins(self) -> list[JSON]:
        with self._database.connect() as conn:
            rows = conn.execute(
                "SELECT p.*, s.url AS source_url, s.title AS source_title, s.last_status FROM dsh_plugins p JOIN dsh_plugin_sources s ON s.id = p.source_id ORDER BY p.name, p.id"
            ).fetchall()
            result = []
            for row in rows:
                versions = conn.execute(
                    "SELECT v.*, g.generation AS admission_generation, a.state AS approval_state, a.actor_id AS approval_actor, a.reason AS approval_reason, a.updated_at AS approval_updated_at FROM dsh_plugin_versions v LEFT JOIN dsh_plugin_admission_generations g ON g.plugin_id = v.plugin_id AND g.version = v.version LEFT JOIN dsh_plugin_approvals a ON a.plugin_id = v.plugin_id AND a.version = v.version WHERE v.plugin_id = ? ORDER BY v.publish_timestamp DESC, v.version DESC",
                    (row["id"],),
                ).fetchall()
                result.append(_plugin_projection(row, versions))
            return result

    def set_approval(
        self, plugin_id: str, version: str, *, approved: bool, actor_id: str, reason: str, request_id: str,
        expected_revision: str | None = None,
    ) -> JSON:
        if not _text(version, "version", 100) or not is_exact_version(version):
            raise DSHPluginRegistryError("invalid_version", "dsh 插件版本必须是 SemVer")
        if not isinstance(expected_revision, str) or not expected_revision:
            raise DSHPluginRegistryError("invalid_request", "expected_revision 必须是非空字符串")
        now = self._clock()
        state = "approved" if approved else "revoked"
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            plugin = _plugin(conn, plugin_id)
            version_row = conn.execute("SELECT * FROM dsh_plugin_versions WHERE plugin_id = ? AND version = ?", (plugin_id, version)).fetchone()
            if version_row is None:
                raise DSHPluginRegistryError("version_not_found", "dsh 插件版本不存在")
            generation = _ensure_generation(conn, plugin_id, version)
            if expected_revision != _effective_revision(str(version_row["revision_hash"]), generation):
                raise DSHPluginRegistryError("stale_revision", "插件版本来源已变化，请刷新后重新审查")
            if approved:
                source = _source(conn, str(plugin["source_id"]))
                if not bool(source["enabled"]):
                    raise DSHPluginRegistryError("source_disabled", "插件索引源已停用")
                if source["last_status"] != "ready":
                    raise DSHPluginRegistryError("source_not_ready", "插件索引源尚未就绪，请成功刷新后重新审查")
                if bool(plugin["withdrawn"]) or bool(version_row["withdrawn"]):
                    raise DSHPluginRegistryError("version_withdrawn", "dsh 插件或版本已从受信索引撤下")
            before_row = conn.execute(
                "SELECT v.*, g.generation AS admission_generation, a.state AS approval_state, a.actor_id AS approval_actor, a.reason AS approval_reason, a.updated_at AS approval_updated_at FROM dsh_plugin_versions v LEFT JOIN dsh_plugin_admission_generations g ON g.plugin_id = v.plugin_id AND g.version = v.version LEFT JOIN dsh_plugin_approvals a ON a.plugin_id = v.plugin_id AND a.version = v.version WHERE v.plugin_id = ? AND v.version = ?",
                (plugin_id, version),
            ).fetchone()
            before = _plugin_projection(plugin, [before_row])
            current_approval = before_row["approval_state"]
            if current_approval != state:
                _bump_generation(conn, plugin_id, version)
            conn.execute(
                "INSERT INTO dsh_plugin_approvals (plugin_id, version, state, actor_id, reason, updated_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(plugin_id, version) DO UPDATE SET state = excluded.state, actor_id = excluded.actor_id, reason = excluded.reason, updated_at = excluded.updated_at",
                (plugin_id, version, state, actor_id, reason, now),
            )
            after = _plugin_projection(_plugin(conn, plugin_id), conn.execute("SELECT v.*, g.generation AS admission_generation, a.state AS approval_state, a.actor_id AS approval_actor, a.reason AS approval_reason, a.updated_at AS approval_updated_at FROM dsh_plugin_versions v LEFT JOIN dsh_plugin_admission_generations g ON g.plugin_id = v.plugin_id AND g.version = v.version LEFT JOIN dsh_plugin_approvals a ON a.plugin_id = v.plugin_id AND a.version = v.version WHERE v.plugin_id = ? ORDER BY v.publish_timestamp DESC, v.version DESC", (plugin_id,)).fetchall())
            _audit(conn, actor_id, "dsh_plugin", plugin_id, "dsh_plugin_approve" if approved else "dsh_plugin_revoke", reason, before, after, request_id)
            conn.commit()
        return after

    def resolve_admission(self, requested_versions: list[dict[str, object]]) -> JSON:
        """Resolve an exact, all-or-nothing internal admission snapshot."""
        requested = _normalize_requested_versions(requested_versions)
        with self._database.connect() as conn:
            conn.execute("BEGIN")
            return _resolve_admission(conn, requested)

    def revalidate_admission(self, snapshot: JSON) -> JSON:
        """Re-resolve a previously issued snapshot and reject stale state."""
        with self._database.connect() as conn:
            conn.execute("BEGIN")
            return self.revalidate_admission_in(conn, snapshot)

    def revalidate_admission_in(self, conn: sqlite3.Connection, snapshot: JSON) -> JSON:
        """Revalidate admission on the caller's transaction without I/O or commit."""
        normalized = _normalize_snapshot(snapshot)
        requested = [
            {"plugin_id": item["plugin_id"], "version": item["version"], "expected_revision": item["revision_hash"]}
            for item in normalized["plugins"]
        ]
        current = _resolve_admission(conn, requested)
        if current != normalized:
            raise DSHPluginRegistryError("admission_stale", "dsh 插件准入快照已失效")
        return current


_ADMISSION_REQUEST_FIELDS = {"plugin_id", "version", "expected_revision"}
_ADMISSION_PLUGIN_FIELDS = {"source_id", "plugin_id", "name", "version", "revision_hash", "admission_generation", "source", "engines"}


def _normalize_requested_versions(value: object) -> list[JSON]:
    if not isinstance(value, list):
        raise DSHPluginRegistryError("admission_invalid", "requested_versions 必须是列表")
    result: list[JSON] = []
    seen: set[tuple[str, str]] = set()
    for item in value:
        if not isinstance(item, dict) or set(item) != _ADMISSION_REQUEST_FIELDS:
            raise DSHPluginRegistryError("admission_invalid", "每个准入请求必须只包含 plugin_id、version、expected_revision")
        if not all(isinstance(item[field], str) and item[field].strip() for field in _ADMISSION_REQUEST_FIELDS):
            raise DSHPluginRegistryError("admission_invalid", "准入请求字段必须是非空字符串")
        key = (item["plugin_id"], item["version"])
        if key in seen:
            raise DSHPluginRegistryError("admission_duplicate", "准入请求不能重复插件版本")
        seen.add(key)
        result.append({field: item[field] for field in ("plugin_id", "version", "expected_revision")})
    return result


def _normalize_snapshot(value: object) -> JSON:
    if not isinstance(value, dict) or set(value) != {"plugins", "snapshot_digest"}:
        raise DSHPluginRegistryError("admission_invalid", "准入快照字段无效")
    if not isinstance(value["snapshot_digest"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["snapshot_digest"]):
        raise DSHPluginRegistryError("admission_invalid", "准入快照 digest 无效")
    if not isinstance(value["plugins"], list):
        raise DSHPluginRegistryError("admission_invalid", "准入快照 plugins 必须是列表")
    plugins: list[JSON] = []
    seen: set[tuple[str, str]] = set()
    for item in value["plugins"]:
        if not isinstance(item, dict) or set(item) != _ADMISSION_PLUGIN_FIELDS:
            raise DSHPluginRegistryError("admission_invalid", "准入快照插件字段无效")
        if not all(isinstance(item[field], str) and item[field].strip() for field in ("source_id", "plugin_id", "name", "version", "revision_hash")):
            raise DSHPluginRegistryError("admission_invalid", "准入快照标识字段无效")
        if not re.fullmatch(r"[0-9a-f]{64}", item["revision_hash"]):
            raise DSHPluginRegistryError("admission_invalid", "准入快照 revision 无效")
        if type(item["admission_generation"]) is not int or item["admission_generation"] < 1:
            raise DSHPluginRegistryError("admission_invalid", "准入快照 generation 无效")
        if not isinstance(item["source"], dict) or not isinstance(item["engines"], dict):
            raise DSHPluginRegistryError("admission_invalid", "准入快照 source/engines 无效")
        key = (item["plugin_id"], item["version"])
        if key in seen:
            raise DSHPluginRegistryError("admission_duplicate", "准入快照不能重复插件版本")
        seen.add(key)
        plugins.append({field: item[field] for field in _ADMISSION_PLUGIN_FIELDS})
    plugins.sort(key=lambda item: (str(item["plugin_id"]), str(item["version"])))
    normalized = {"plugins": plugins, "snapshot_digest": value["snapshot_digest"]}
    if _snapshot_digest(plugins) != normalized["snapshot_digest"]:
        raise DSHPluginRegistryError("admission_stale", "准入快照 digest 不匹配")
    return normalized


def _resolve_admission(conn: sqlite3.Connection, requested: list[JSON]) -> JSON:
    plugins: list[JSON] = []
    for item in requested:
        plugin = _plugin(conn, str(item["plugin_id"]))
        version = conn.execute(
            "SELECT v.*, g.generation AS admission_generation, a.state AS approval_state FROM dsh_plugin_versions v LEFT JOIN dsh_plugin_admission_generations g ON g.plugin_id = v.plugin_id AND g.version = v.version LEFT JOIN dsh_plugin_approvals a ON a.plugin_id = v.plugin_id AND a.version = v.version WHERE v.plugin_id = ? AND v.version = ?",
            (item["plugin_id"], item["version"]),
        ).fetchone()
        if version is None:
            raise DSHPluginRegistryError("version_not_found", "dsh 插件版本不存在")
        source = _source(conn, str(plugin["source_id"]))
        if not bool(source["enabled"]):
            raise DSHPluginRegistryError("source_disabled", "插件索引源已停用")
        if source["last_status"] != "ready":
            raise DSHPluginRegistryError("source_not_ready", "插件索引源尚未就绪")
        if bool(plugin["withdrawn"]) or bool(version["withdrawn"]):
            raise DSHPluginRegistryError("version_withdrawn", "dsh 插件或版本已从受信索引撤下")
        if version["approval_state"] != "approved":
            raise DSHPluginRegistryError("admission_not_approved", "dsh 插件版本尚未获准")
        generation = int(version["admission_generation"] or 1)
        revision = _effective_revision(str(version["revision_hash"]), generation)
        if item["expected_revision"] != revision:
            raise DSHPluginRegistryError("stale_revision", "插件版本来源或准入代次已变化")
        plugins.append({
            "source_id": str(plugin["source_id"]),
            "plugin_id": str(plugin["id"]),
            "name": str(plugin["name"]),
            "version": str(version["version"]),
            "revision_hash": revision,
            "admission_generation": generation,
            "source": json.loads(str(version["source_json"])),
            "engines": json.loads(str(version["engines_json"])),
        })
    plugins.sort(key=lambda item: (str(item["plugin_id"]), str(item["version"])))
    return {"plugins": plugins, "snapshot_digest": _snapshot_digest(plugins)}


def _snapshot_digest(plugins: list[JSON]) -> str:
    return hashlib.sha256(_canonical_json({"plugins": plugins}).encode("utf-8")).hexdigest()


def _fetch_index(url: str) -> bytes:
    _validate_fetch_target(url)
    req = request.Request(url, headers={"Accept": "application/json", "User-Agent": "AIOps-DSH-Plugin-Center/1"})
    try:
        opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())
        with opener.open(req, timeout=15) as response:
            if response.status < 200 or response.status >= 300:
                raise DSHPluginRegistryError("index_fetch_failed", f"插件索引返回 HTTP {response.status}")
            return response.read(8 * 1024 * 1024 + 1)
    except DSHPluginRegistryError:
        raise
    except Exception as exc:
        raise DSHPluginRegistryError("index_fetch_failed", "插件索引暂时不可用") from exc


def _validate_fetch_target(url: str) -> None:
    hostname = urlparse(url).hostname
    if not hostname:
        raise DSHPluginRegistryError("invalid_source_url", "插件索引 URL 缺少主机名")
    allowlisted = {
        item.strip().lower()
        for item in os.getenv("AIOPS_DSH_PLUGIN_SOURCE_HOSTS", "").split(",")
        if item.strip()
    }
    if hostname.lower() in allowlisted:
        return
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)}
    except OSError as exc:
        raise DSHPluginRegistryError("index_fetch_failed", "插件索引主机无法解析") from exc
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise DSHPluginRegistryError("invalid_source_url", "插件索引主机必须解析到公网地址")


def _text(value: object, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise DSHPluginRegistryError("invalid_request", f"{field} 无效")
    return value.strip()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _revision_hash(version: JSON) -> str:
    payload = {"version": version["version"], "publishTimestamp": version["publishTimestamp"], "source": version["source"], "engines": version.get("engines", {})}
    return hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()


def _effective_revision(base_revision: str, generation: int) -> str:
    return hashlib.sha256(_canonical_json({"revision_hash": base_revision, "admission_generation": generation}).encode("utf-8")).hexdigest()


def _plugin_metadata_fingerprint(value: object) -> str:
    if isinstance(value, sqlite3.Row):
        payload = {
            "title": _localized_value(value["title"]),
            "description": _localized_value(value["description"]),
            "author": value["author"],
            "homepage": value["homepage"],
            "repository": json.loads(str(value["repository_json"])) if value["repository_json"] else None,
            "metadata": json.loads(str(value["metadata_json"])),
            "icon": value["icon"],
            "index_metadata": json.loads(value["index_metadata_json"]) if value["index_metadata_json"] is not None else None,
        }
    else:
        payload = {
            "title": value.get("title"),
            "description": value.get("description"),
            "author": value.get("author"),
            "homepage": value.get("homepage"),
            "repository": value.get("repository"),
            "metadata": value.get("metadata", {}),
            "icon": value.get("icon"),
            "index_metadata": value.get("index_metadata"),
        }
    # Empty historical metadata already represented an empty display snapshot.
    # Normalize only this empty value for comparison; never rewrite old opaque data.
    if payload["metadata"] == {}:
        payload["metadata"] = {"keywords": [], "labels": [], "sortKeys": {}}
    if payload["index_metadata"] is None:
        payload["index_metadata"] = {"categories": {}, "labels": {}, "sortKeys": {}}
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _ensure_generation(conn: sqlite3.Connection, plugin_id: str, version: str) -> int:
    row = conn.execute(
        "SELECT generation FROM dsh_plugin_admission_generations WHERE plugin_id = ? AND version = ?",
        (plugin_id, version),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO dsh_plugin_admission_generations (plugin_id, version, generation) VALUES (?, ?, 1)",
            (plugin_id, version),
        )
        return 1
    return int(row["generation"])


def _bump_generation(conn: sqlite3.Connection, plugin_id: str, version: str) -> int:
    _ensure_generation(conn, plugin_id, version)
    conn.execute(
        "UPDATE dsh_plugin_admission_generations SET generation = generation + 1 WHERE plugin_id = ? AND version = ?",
        (plugin_id, version),
    )
    return _ensure_generation(conn, plugin_id, version)


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise DSHPluginRegistryError("index_fetch_failed", "插件索引禁止跳转")


def _source(conn: sqlite3.Connection, source_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM dsh_plugin_sources WHERE id = ?", (source_id,)).fetchone()
    if row is None:
        raise DSHPluginRegistryError("source_not_found", "插件索引源不存在")
    return row


def _plugin(conn: sqlite3.Connection, plugin_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT p.*, s.url AS source_url, s.title AS source_title, s.last_status FROM dsh_plugins p JOIN dsh_plugin_sources s ON s.id = p.source_id WHERE p.id = ?", (plugin_id,)).fetchone()
    if row is None:
        raise DSHPluginRegistryError("plugin_not_found", "dsh 插件不存在")
    return row


def _source_projection(row: sqlite3.Row) -> JSON:
    return {"metadata": json.loads(row["metadata_json"]) if row["metadata_json"] is not None else None, "id": str(row["id"]), "url": str(row["url"]), "title": _localized_value(row["title"]), "description": _localized_value(row["description"]), "enabled": bool(row["enabled"]), "last_status": str(row["last_status"]), "last_error": row["last_error"], "last_fetched_at": row["last_fetched_at"], "created_at": float(row["created_at"]), "updated_at": float(row["updated_at"])}


def _plugin_projection(row: sqlite3.Row, versions: list[sqlite3.Row]) -> JSON:
    def value(version: sqlite3.Row, key: str, default: object = None) -> object:
        return version[key] if key in version.keys() else default

    return {
        "id": str(row["id"]), "source_id": str(row["source_id"]), "source_url": str(row["source_url"]),
        "source_title": _localized_value(row["source_title"]), "name": str(row["name"]), "title": _localized_value(row["title"]),
        "description": _localized_value(row["description"]), "author": row["author"], "homepage": row["homepage"],
        "repository": json.loads(str(row["repository_json"])) if row["repository_json"] else None,
        "metadata": json.loads(str(row["metadata_json"])),
        "icon": row["icon"],
        "metadata_format": "legacy" if row["index_metadata_json"] is None else "format1",
        "index_metadata": json.loads(row["index_metadata_json"]) if row["index_metadata_json"] is not None else None,
        "availability": "withdrawn" if "withdrawn" in row.keys() and bool(row["withdrawn"]) else "listed",
        "versions": sort_versions([{
            "version": str(version["version"]), "publish_timestamp": float(version["publish_timestamp"]),
            "revision_hash": _effective_revision(str(version["revision_hash"]), int(value(version, "admission_generation", 1) or 1)),
            "source": json.loads(str(version["source_json"])), "engines": json.loads(str(version["engines_json"])),
            "approval": {
                "state": "withdrawn" if bool(value(version, "withdrawn", 0)) else (value(version, "approval_state") or "unapproved"), "actor_id": value(version, "approval_actor"),
                "reason": value(version, "approval_reason"), "updated_at": value(version, "approval_updated_at"),
            },
        } for version in versions]),
        "created_at": float(row["created_at"]), "updated_at": float(row["updated_at"]),
    }


def _audit(conn: sqlite3.Connection, actor_id: str, target_type: str, target_id: str, action: str, reason: str, before: JSON | None, after: JSON | None, request_id: str, *, result: str = "success") -> None:
    insert_admin_audit(conn, actor_id=actor_id, target_type=target_type, target_id=target_id, action=action, reason=reason, before=before, after=after, result=result, request_id=request_id)


def _localized_storage(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, (str, dict)):
        return _json(value)
    raise DSHPluginRegistryError("invalid_index", "localized text 无效")


def _localized_value(value: object) -> object:
    if not isinstance(value, str) or not value:
        return value
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return value
    return decoded if isinstance(decoded, (str, dict)) else value
