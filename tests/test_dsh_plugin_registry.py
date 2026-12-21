from __future__ import annotations

import json
from types import SimpleNamespace
from pathlib import Path

import pytest

from apps.aiops_k8s_gateway.dsh_plugin_registry import (
    DSHPluginRegistry,
    DSHPluginRegistryError,
    parse_index,
)
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.dsh_plugin_registry_http import DSHPluginRegistryHTTPAdapter


def _index() -> bytes:
    return json.dumps({
        "format": 1,
        "title": {"en": "Team plugins", "zh": "团队插件"},
        "plugins": [{
            "name": "@team/dsh-k8s",
            "title": {"en": "Kubernetes", "zh": "Kubernetes 运维"},
            "description": "Read cluster facts through dsh.",
            "author": "Platform",
            "versions": [{
                "version": "1.2.0",
                "publishTimestamp": 1_800_000_000,
                "source": {"type": "git", "url": "https://github.com/team/plugins", "commit": "a" * 40, "path": "packages/k8s"},
                "engines": {"dsh": ">=0.2.0"},
            }],
        }],
    }).encode()


def _approved_registry(tmp_path: Path, current: list[bytes] | None = None):
    database = GatewayDatabase(tmp_path / "gateway.db")
    content = current if current is not None else [_index()]
    registry = DSHPluginRegistry(database, id_factory=lambda: "source-team", fetcher=lambda _url: content[0])
    source = registry.add_source(url="https://plugins.example.test/index.json", actor_id="admin", reason="add", request_id="setup-1")
    registry.refresh_source(source["id"], actor_id="admin", reason="initial", request_id="setup-2")
    plugin = registry.list_plugins()[0]
    version = plugin["versions"][0]
    registry.set_approval(str(plugin["id"]), "1.2.0", approved=True, expected_revision=str(version["revision_hash"]), actor_id="admin", reason="reviewed", request_id="setup-3")
    return database, registry, source, content


def test_parse_index_requires_fixed_git_source() -> None:
    parsed = parse_index(_index())
    assert parsed["plugins"][0]["name"] == "@team/dsh-k8s"
    assert parsed["plugins"][0]["versions"][0]["source"]["commit"] == "a" * 40
    with pytest.raises(DSHPluginRegistryError, match="Git source"):
        parse_index(_index().replace(("a" * 40).encode(), b"latest"))


def test_registry_refreshes_index_and_admin_approves_exact_version(tmp_path: Path) -> None:
    database = GatewayDatabase(tmp_path / "gateway.db")
    registry = DSHPluginRegistry(
        database,
        id_factory=lambda: "source-team",
        fetcher=lambda _url: _index(),
    )
    source = registry.add_source(url="https://plugins.example.test/index.json", actor_id="admin", reason="trust team index", request_id="req-1")
    assert source["last_status"] == "never"
    refreshed = registry.refresh_source(source["id"], actor_id="admin", reason="refresh catalog", request_id="req-2")
    assert refreshed["last_status"] == "ready"
    plugins = registry.list_plugins()
    assert len(plugins) == 1
    assert plugins[0]["versions"][0]["approval"]["state"] == "unapproved"
    approved = registry.set_approval(
        str(plugins[0]["id"]), "1.2.0", approved=True,
        expected_revision=str(plugins[0]["versions"][0]["revision_hash"]),
        actor_id="admin", reason="allow reviewed plugin", request_id="req-3",
    )
    assert approved["versions"][0]["approval"]["state"] == "approved"
    assert approved["versions"][0]["approval"]["actor_id"] == "admin"
    audit = database.connect().execute(
        "SELECT action, result FROM admin_audit WHERE target_type = 'dsh_plugin' ORDER BY id"
    ).fetchall()
    assert [(row[0], row[1]) for row in audit][-1] == ("dsh_plugin_approve", "success")


def test_public_plugin_version_projection_matches_legacy_response_shape(tmp_path: Path) -> None:
    _database, registry, _source, _content = _approved_registry(tmp_path)
    version = registry.list_plugins()[0]["versions"][0]
    document = json.loads((Path(__file__).parents[1] / "api/openapi/gateway-v1.json").read_text())
    schema = document["components"]["schemas"]["DshPluginVersion"]
    assert schema["additionalProperties"] is False
    assert set(version) == set(schema["properties"])
    assert set(schema["required"]) == set(version)
    assert "admission_generation" not in version


def test_registry_rejects_http_source_and_preserves_failed_refresh(tmp_path: Path) -> None:
    registry = DSHPluginRegistry(GatewayDatabase(tmp_path / "gateway.db"), fetcher=lambda _url: b"broken")
    with pytest.raises(DSHPluginRegistryError, match="HTTPS"):
        registry.add_source(url="http://plugins.example.test/index.json", actor_id="admin", reason="bad", request_id="req")
    source = registry.add_source(url="https://plugins.example.test/index.json", actor_id="admin", reason="add", request_id="req-1")
    with pytest.raises(DSHPluginRegistryError, match="有效 UTF-8 JSON"):
        registry.refresh_source(source["id"], actor_id="admin", reason="refresh", request_id="req-2")
    assert registry.list_sources()[0]["last_status"] == "failed"


def test_disabled_source_cannot_refresh(tmp_path: Path) -> None:
    registry = DSHPluginRegistry(GatewayDatabase(tmp_path / "gateway.db"), fetcher=lambda _url: _index())
    source = registry.add_source(url="https://plugins.example.test/index.json", actor_id="admin", reason="add", request_id="req-1")
    disabled = registry.set_source_enabled(source["id"], enabled=False, actor_id="admin", reason="emergency stop", request_id="req-2")
    assert disabled["enabled"] is False
    with pytest.raises(DSHPluginRegistryError, match="已停用"):
        registry.refresh_source(source["id"], actor_id="admin", reason="try refresh", request_id="req-3")


@pytest.mark.parametrize("withdraw_plugin", [True, False], ids=["plugin", "version"])
def test_refresh_withdraws_removed_version_without_losing_approval_history(tmp_path: Path, withdraw_plugin: bool) -> None:
    database = GatewayDatabase(tmp_path / "gateway.db")
    current = [_index()]
    registry = DSHPluginRegistry(database, id_factory=lambda: "source-team", fetcher=lambda _url: current[0])
    source = registry.add_source(url="https://plugins.example.test/index.json", actor_id="admin", reason="add", request_id="r1")
    registry.refresh_source(source["id"], actor_id="admin", reason="initial", request_id="r2")
    plugin = registry.list_plugins()[0]
    revision = str(plugin["versions"][0]["revision_hash"])
    registry.set_approval(str(plugin["id"]), "1.2.0", approved=True, expected_revision=revision, actor_id="admin", reason="reviewed", request_id="r3")
    document = json.loads(_index())
    if withdraw_plugin:
        document["plugins"] = []
    else:
        document["plugins"][0]["versions"][0]["version"] = "1.3.0"
    current[0] = json.dumps(document).encode()
    registry.refresh_source(source["id"], actor_id="admin", reason="withdraw upstream", request_id="r4")
    withdrawn = registry.list_plugins()[0]
    current_revision = next(v for v in withdrawn["versions"] if v["version"] == "1.2.0")["revision_hash"]
    assert withdrawn["availability"] == ("withdrawn" if withdraw_plugin else "listed")
    assert next(v for v in withdrawn["versions"] if v["version"] == "1.2.0")["approval"]["state"] == "withdrawn"
    with pytest.raises(DSHPluginRegistryError, match="撤下"):
        registry.set_approval(str(plugin["id"]), "1.2.0", approved=True, expected_revision=current_revision, actor_id="admin", reason="reapprove", request_id="r5")
    registry.set_approval(str(plugin["id"]), "1.2.0", approved=False, expected_revision=current_revision, actor_id="admin", reason="emergency revoke", request_id="r6")
    with database.connect() as conn:
        assert conn.execute("SELECT state FROM dsh_plugin_approvals WHERE plugin_id = ? AND version = '1.2.0'", (plugin["id"],)).fetchone()[0] == "revoked"
        assert conn.execute("SELECT action FROM admin_audit WHERE request_id = 'r6'").fetchone()[0] == "dsh_plugin_revoke"


@pytest.mark.parametrize("source_state, error_code", [("disabled", "source_disabled"), ("failed", "source_not_ready")])
def test_unavailable_source_rejects_approval_but_allows_revocation(tmp_path: Path, source_state: str, error_code: str) -> None:
    current = [_index()]
    registry = DSHPluginRegistry(GatewayDatabase(tmp_path / "gateway.db"), fetcher=lambda _url: current[0])
    source = registry.add_source(url="https://plugins.example.test/index.json", actor_id="admin", reason="add", request_id="r1")
    registry.refresh_source(source["id"], actor_id="admin", reason="initial", request_id="r2")
    plugin = registry.list_plugins()[0]
    approval = dict(expected_revision=str(plugin["versions"][0]["revision_hash"]), actor_id="admin", reason="reviewed", request_id="r3")
    registry.set_approval(str(plugin["id"]), "1.2.0", approved=True, **approval)
    if source_state == "disabled":
        registry.set_source_enabled(source["id"], enabled=False, actor_id="admin", reason="stop source", request_id="r4")
    else:
        current[0] = b"broken"
        with pytest.raises(DSHPluginRegistryError):
            registry.refresh_source(source["id"], actor_id="admin", reason="refresh", request_id="r4")
    current_revision = registry.list_plugins()[0]["versions"][0]["revision_hash"]
    with pytest.raises(DSHPluginRegistryError) as rejected:
        registry.set_approval(str(plugin["id"]), "1.2.0", approved=True, expected_revision=current_revision, actor_id="admin", reason="reviewed again", request_id="r5")
    assert rejected.value.code == error_code
    revoked = registry.set_approval(str(plugin["id"]), "1.2.0", approved=False, expected_revision=current_revision, actor_id="admin", reason="emergency revoke", request_id="r6")
    assert revoked["versions"][0]["approval"]["state"] == "revoked"


@pytest.mark.parametrize("approved", [True, False], ids=["approve", "revoke"])
@pytest.mark.parametrize("revision_args, error_code", [
    ({}, "invalid_request"),
    ({"expected_revision": ""}, "invalid_request"),
    ({"expected_revision": "0" * 64}, "stale_revision"),
], ids=["missing", "empty", "stale"])
def test_domain_requires_current_revision_for_approval_and_revocation(tmp_path: Path, approved: bool, revision_args: dict, error_code: str) -> None:
    database = GatewayDatabase(tmp_path / "gateway.db")
    registry = DSHPluginRegistry(database, fetcher=lambda _url: _index())
    source = registry.add_source(url="https://plugins.example.test/index.json", actor_id="admin", reason="add", request_id="r1")
    registry.refresh_source(source["id"], actor_id="admin", reason="initial", request_id="r2")
    plugin = registry.list_plugins()[0]
    registry.set_approval(str(plugin["id"]), "1.2.0", approved=True, expected_revision=str(plugin["versions"][0]["revision_hash"]), actor_id="admin", reason="reviewed", request_id="r3")
    with pytest.raises(DSHPluginRegistryError) as rejected:
        registry.set_approval(str(plugin["id"]), "1.2.0", approved=approved, actor_id="admin", reason="outdated review", request_id="r4", **revision_args)
    assert rejected.value.code == error_code
    assert registry.list_plugins()[0]["versions"][0]["approval"]["state"] == "approved"
    with database.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM admin_audit WHERE request_id = 'r4' AND result = 'success'").fetchone()[0] == 0


def test_refresh_changes_revision_and_requires_explicit_reapproval(tmp_path: Path) -> None:
    database = GatewayDatabase(tmp_path / "gateway.db")
    current = [_index()]
    registry = DSHPluginRegistry(database, id_factory=lambda: "source-team", fetcher=lambda _url: current[0])
    source = registry.add_source(url="https://plugins.example.test/index.json", actor_id="admin", reason="add", request_id="r1")
    registry.refresh_source(source["id"], actor_id="admin", reason="initial", request_id="r2")
    plugin = registry.list_plugins()[0]
    revision = str(plugin["versions"][0]["revision_hash"])
    registry.set_approval(str(plugin["id"]), "1.2.0", approved=True, expected_revision=revision, actor_id="admin", reason="reviewed", request_id="r3")
    changed = json.loads(current[0])
    changed["plugins"][0]["versions"][0]["source"]["commit"] = "b" * 40
    current[0] = json.dumps(changed).encode()
    registry.refresh_source(source["id"], actor_id="admin", reason="upstream changed", request_id="r4")
    updated = registry.list_plugins()[0]["versions"][0]
    assert updated["revision_hash"] != revision
    assert updated["approval"]["state"] == "revoked"
    with pytest.raises(DSHPluginRegistryError, match="来源已变化"):
        registry.set_approval(str(plugin["id"]), "1.2.0", approved=True, expected_revision=revision, actor_id="admin", reason="stale", request_id="r5")
    approved = registry.set_approval(str(plugin["id"]), "1.2.0", approved=True, expected_revision=str(updated["revision_hash"]), actor_id="admin", reason="review changed source", request_id="r6")
    assert approved["versions"][0]["approval"]["state"] == "approved"


def test_refresh_same_revision_keeps_approval(tmp_path: Path) -> None:
    database = GatewayDatabase(tmp_path / "gateway.db")
    registry = DSHPluginRegistry(database, id_factory=lambda: "source-team", fetcher=lambda _url: _index())
    source = registry.add_source(url="https://plugins.example.test/index.json", actor_id="admin", reason="add", request_id="r1")
    registry.refresh_source(source["id"], actor_id="admin", reason="initial", request_id="r2")
    plugin = registry.list_plugins()[0]
    revision = str(plugin["versions"][0]["revision_hash"])
    registry.set_approval(str(plugin["id"]), "1.2.0", approved=True, expected_revision=revision, actor_id="admin", reason="reviewed", request_id="r3")
    registry.refresh_source(source["id"], actor_id="admin", reason="repeat refresh", request_id="r4")
    assert registry.list_plugins()[0]["versions"][0]["approval"]["state"] == "approved"


def test_index_rejects_unsafe_timestamp_and_git_path() -> None:
    document = json.loads(_index())
    document["plugins"][0]["versions"][0]["publishTimestamp"] = True
    with pytest.raises(DSHPluginRegistryError, match="发布时间"):
        parse_index(json.dumps(document).encode())
    document["plugins"][0]["versions"][0]["publishTimestamp"] = 1_800_000_000
    document["plugins"][0]["versions"][0]["source"]["path"] = "../secrets"
    with pytest.raises(DSHPluginRegistryError, match="Git path"):
        parse_index(json.dumps(document).encode())


def test_http_adapter_rejects_wrong_method_and_binds_approval_revision() -> None:
    calls: list[dict[str, object]] = []

    class Handler:
        def __init__(self, command: str, body: dict[str, object] | None = None) -> None:
            self.command = command
            self._body = body or {}
            self.status = None
            self.payload = None

        def read_json_body(self):
            return dict(self._body)

        def write_json(self, status, payload):
            self.status, self.payload = status, payload

    class Registry:
        def set_approval(self, plugin_id, version, **kwargs):
            calls.append({"plugin_id": plugin_id, "version": version, **kwargs})
            return {"id": plugin_id}

    session = SimpleNamespace(actor=SimpleNamespace(actor_id="admin"))
    adapter = DSHPluginRegistryHTTPAdapter(
        Registry(), lambda *_args, **_kwargs: session, lambda *_args, **_kwargs: True,
        lambda _handler: "req", lambda code, message, request_id: {"error": {"code": code, "message": message, "request_id": request_id}},
    )
    wrong = Handler("GET")
    assert adapter.dispatch(wrong, "/api/v1/admin/dsh-plugins/plugin/approve") is True
    assert wrong.status == 405
    approve = Handler("POST", {"version": "1.2.0", "approved": True, "expected_revision": "a" * 64, "reason": "review"})
    assert adapter.dispatch(approve, "/api/v1/admin/dsh-plugins/plugin/approve") is True
    assert approve.status == 200
    assert calls[0]["expected_revision"] == "a" * 64

    def reject_unready_source(*_args, **_kwargs):
        raise DSHPluginRegistryError("source_not_ready", "插件索引源尚未就绪")

    adapter.registry.set_approval = reject_unready_source
    assert adapter.dispatch(approve, "/api/v1/admin/dsh-plugins/plugin/approve") is True
    assert approve.status == 409
    assert approve.payload["error"]["code"] == "source_not_ready"


def test_resolve_admission_returns_canonical_exact_snapshot_and_empty_profile(tmp_path: Path) -> None:
    database, registry, _source, _content = _approved_registry(tmp_path)
    plugin = registry.list_plugins()[0]
    version = plugin["versions"][0]
    requested = [{"plugin_id": plugin["id"], "version": version["version"], "expected_revision": version["revision_hash"]}]
    snapshot = registry.resolve_admission(requested)
    assert set(snapshot) == {"plugins", "snapshot_digest"}
    assert set(snapshot["plugins"][0]) == {"source_id", "plugin_id", "name", "version", "revision_hash", "admission_generation", "source", "engines"}
    assert snapshot["plugins"][0]["source"] == version["source"]
    assert snapshot["plugins"][0]["engines"] == version["engines"]
    assert registry.revalidate_admission(snapshot) == snapshot
    empty = registry.resolve_admission([])
    assert empty["plugins"] == []
    assert registry.revalidate_admission(empty) == empty
    with database.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM dsh_plugin_admission_generations").fetchone()[0] == 1


def test_resolve_admission_is_exact_and_all_or_nothing(tmp_path: Path) -> None:
    _database, registry, _source, _content = _approved_registry(tmp_path)
    plugin = registry.list_plugins()[0]
    version = plugin["versions"][0]
    valid = {"plugin_id": plugin["id"], "version": version["version"], "expected_revision": version["revision_hash"]}
    with pytest.raises(DSHPluginRegistryError) as extra:
        registry.resolve_admission([{**valid, "extra": True}])
    assert extra.value.code == "admission_invalid"
    with pytest.raises(DSHPluginRegistryError) as duplicate:
        registry.resolve_admission([valid, dict(valid)])
    assert duplicate.value.code == "admission_duplicate"
    with pytest.raises(DSHPluginRegistryError) as atomic:
        registry.resolve_admission([valid, {"plugin_id": plugin["id"], "version": "9.9.9", "expected_revision": "0" * 64}])
    assert atomic.value.code == "version_not_found"


def test_same_content_refresh_preserves_generation_and_snapshot(tmp_path: Path) -> None:
    _database, registry, source, _content = _approved_registry(tmp_path)
    plugin = registry.list_plugins()[0]
    snapshot = registry.resolve_admission([{"plugin_id": plugin["id"], "version": "1.2.0", "expected_revision": plugin["versions"][0]["revision_hash"]}])
    registry.refresh_source(source["id"], actor_id="admin", reason="same content", request_id="same-refresh")
    current = registry.list_plugins()[0]["versions"][0]
    with registry.database.connect() as conn:
        generation = conn.execute(
            "SELECT generation FROM dsh_plugin_admission_generations WHERE plugin_id = ? AND version = '1.2.0'",
            (plugin["id"],),
        ).fetchone()[0]
    assert generation == snapshot["plugins"][0]["admission_generation"]
    assert current["revision_hash"] == snapshot["plugins"][0]["revision_hash"]
    assert registry.revalidate_admission(snapshot) == snapshot


def test_revalidate_rejects_source_toggle_revoke_reapprove_and_withdraw_reappear(tmp_path: Path) -> None:
    database, registry, source, content = _approved_registry(tmp_path)
    plugin = registry.list_plugins()[0]
    snapshot = registry.resolve_admission([{"plugin_id": plugin["id"], "version": "1.2.0", "expected_revision": plugin["versions"][0]["revision_hash"]}])
    registry.set_source_enabled(source["id"], enabled=False, actor_id="admin", reason="disable", request_id="invalidate-1")
    with pytest.raises(DSHPluginRegistryError) as disabled:
        registry.revalidate_admission(snapshot)
    assert disabled.value.code == "source_disabled"
    registry.set_source_enabled(source["id"], enabled=True, actor_id="admin", reason="enable", request_id="invalidate-2")
    with pytest.raises(DSHPluginRegistryError) as toggled:
        registry.revalidate_admission(snapshot)
    assert toggled.value.code == "stale_revision"

    current = registry.list_plugins()[0]["versions"][0]
    registry.set_approval(str(plugin["id"]), "1.2.0", approved=False, expected_revision=current["revision_hash"], actor_id="admin", reason="revoke", request_id="invalidate-3")
    with pytest.raises(DSHPluginRegistryError) as revoked:
        registry.revalidate_admission(snapshot)
    assert revoked.value.code == "admission_not_approved"
    current = registry.list_plugins()[0]["versions"][0]
    registry.set_approval(str(plugin["id"]), "1.2.0", approved=True, expected_revision=current["revision_hash"], actor_id="admin", reason="reapprove", request_id="invalidate-4")
    with pytest.raises(DSHPluginRegistryError) as reapproved:
        registry.revalidate_admission(snapshot)
    assert reapproved.value.code == "stale_revision"

    content[0] = json.dumps({"format": 1, "title": "Team plugins", "plugins": []}).encode()
    registry.refresh_source(source["id"], actor_id="admin", reason="withdraw", request_id="invalidate-5")
    with pytest.raises(DSHPluginRegistryError) as withdrawn:
        registry.revalidate_admission(snapshot)
    assert withdrawn.value.code == "version_withdrawn" or withdrawn.value.code == "admission_not_approved"
    content[0] = _index()
    registry.refresh_source(source["id"], actor_id="admin", reason="reappear", request_id="invalidate-6")
    with pytest.raises(DSHPluginRegistryError) as reappeared:
        registry.revalidate_admission(snapshot)
    assert reappeared.value.code == "admission_not_approved"
    with database.connect() as conn:
        generation = conn.execute("SELECT generation FROM dsh_plugin_admission_generations WHERE plugin_id = ? AND version = '1.2.0'", (plugin["id"],)).fetchone()[0]
    assert generation > snapshot["plugins"][0]["admission_generation"]


def test_revalidate_rejects_plugin_metadata_change(tmp_path: Path) -> None:
    _database, registry, source, content = _approved_registry(tmp_path)
    plugin = registry.list_plugins()[0]
    snapshot = registry.resolve_admission([{"plugin_id": plugin["id"], "version": "1.2.0", "expected_revision": plugin["versions"][0]["revision_hash"]}])
    changed = json.loads(content[0])
    changed["plugins"][0]["description"] = "changed metadata"
    content[0] = json.dumps(changed).encode()
    registry.refresh_source(source["id"], actor_id="admin", reason="metadata changed", request_id="metadata-1")
    with pytest.raises(DSHPluginRegistryError) as stale:
        registry.revalidate_admission(snapshot)
    assert stale.value.code == "admission_not_approved"


def test_revalidate_admission_in_uses_caller_connection_without_nested_write(tmp_path: Path) -> None:
    database, registry, source, _ = _approved_registry(tmp_path)
    plugin = registry.list_plugins()[0]
    snapshot = registry.resolve_admission([{"plugin_id": plugin["id"], "version": "1.2.0",
                                            "expected_revision": plugin["versions"][0]["revision_hash"]}])
    with database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert registry.revalidate_admission_in(conn, snapshot) == snapshot
        conn.execute("UPDATE dsh_plugin_sources SET enabled=0 WHERE id=?", (source["id"],))
        with pytest.raises(DSHPluginRegistryError) as revoked:
            registry.revalidate_admission_in(conn, snapshot)
        assert revoked.value.code == "source_disabled"
        assert conn.in_transaction
        conn.rollback()
    assert registry.revalidate_admission(snapshot) == snapshot


def _validate_response(name, payload):
    import jsonschema
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    jsonschema.Draft202012Validator(spec["components"]["schemas"][name], resolver=jsonschema.RefResolver.from_schema(spec)).validate(payload)


def test_format1_snapshot_roundtrip_and_complete_response_contract(tmp_path):
    content = [json.loads(_index())]
    content[0]["metadata"] = {"labels": {"reviewed": {"title": {"en": "Reviewed", "zh": "已审查"}}}}
    content[0]["plugins"][0].update(icon="icons/tool.png", metadata={"labels": ["reviewed"]})
    registry = DSHPluginRegistry(GatewayDatabase(tmp_path / "gateway.db"), fetcher=lambda _: json.dumps(content[0]).encode())
    source = registry.add_source(url="https://plugins.example.test/index.json", actor_id="admin", reason="add", request_id="add")
    assert source["metadata"] is None
    _validate_response("DshPluginSourceResponse", {"request_id": "add", "source": source})
    registry.refresh_source(source["id"], actor_id="admin", reason="refresh", request_id="refresh")
    plugin = registry.list_plugins()[0]
    assert plugin["icon"] == "https://plugins.example.test/icons/tool.png"
    assert plugin["metadata_format"] == "format1"
    assert plugin["metadata"] == {"keywords": [], "labels": ["reviewed"], "sortKeys": {}}
    assert plugin["index_metadata"]["labels"]["reviewed"]["title"]["zh"] == "已审查"
    _validate_response("DshPluginListResponse", {"request_id": "list", "plugins": registry.list_plugins()})
    _validate_response("DshPluginSourceListResponse", {"request_id": "sources", "sources": registry.list_sources()})
    approved = registry.set_approval(plugin["id"], "1.2.0", approved=True, expected_revision=plugin["versions"][0]["revision_hash"], actor_id="admin", reason="approve", request_id="approve")
    _validate_response("DshPluginResponse", {"request_id": "approve", "plugin": approved})
    revision = approved["versions"][0]["revision_hash"]
    registry.refresh_source(source["id"], actor_id="admin", reason="same", request_id="same")
    assert registry.list_plugins()[0]["versions"][0]["revision_hash"] == revision
    content[0]["metadata"]["labels"]["reviewed"]["title"]["zh"] = "重新命名"
    registry.refresh_source(source["id"], actor_id="admin", reason="relabel", request_id="relabel")
    changed = registry.list_plugins()[0]
    assert changed["versions"][0]["approval"]["state"] == "revoked"
    assert changed["versions"][0]["revision_hash"] != revision
    revision = changed["versions"][0]["revision_hash"]
    content[0]["plugins"][0]["icon"] = "data:image/png;base64,iVBORw=="
    registry.refresh_source(source["id"], actor_id="admin", reason="new icon", request_id="icon")
    assert registry.list_plugins()[0]["versions"][0]["revision_hash"] != revision


@pytest.mark.parametrize("opaque", [{}, {"custom": {"claim": "unmodified"}, "labels": "old opaque value"}])
def test_forward_upgrade_retains_opaque_snapshot_and_failed_refresh(tmp_path, opaque):
    database, registry, source, content = _approved_registry(tmp_path)
    initial = registry.list_plugins()[0]
    old_revision = initial["versions"][0]["revision_hash"]
    # A synthetic pre-101 fixture, never a user database. Existing catalog rows
    # and all earlier migration records remain intact during the forward upgrade.
    with database.connect() as conn:
        conn.execute("UPDATE dsh_plugins SET metadata_json=?", (json.dumps(opaque),))
        conn.execute("ALTER TABLE dsh_plugins DROP COLUMN icon")
        conn.execute("ALTER TABLE dsh_plugins DROP COLUMN index_metadata_json")
        conn.execute("ALTER TABLE dsh_plugin_sources DROP COLUMN metadata_json")
        conn.execute("DELETE FROM schema_migrations WHERE version=101")
    upgraded = registry.list_plugins()[0]
    assert upgraded["metadata"] == opaque
    assert upgraded["metadata_format"] == "legacy" and upgraded["index_metadata"] is None
    assert upgraded["icon"] is None
    assert upgraded["versions"][0]["revision_hash"] == old_revision
    _validate_response("DshPluginResponse", {"request_id": "legacy", "plugin": upgraded})
    content[0] = b"broken"
    with pytest.raises(DSHPluginRegistryError):
        registry.refresh_source(source["id"], actor_id="admin", reason="failed", request_id="failed")
    assert registry.list_plugins()[0]["metadata"] == opaque
    assert registry.list_sources()[0]["last_status"] == "failed"
    assert registry.list_sources()[0]["metadata"] is None
    content[0] = _index()
    registry.refresh_source(source["id"], actor_id="admin", reason="valid", request_id="valid")
    current = registry.list_plugins()[0]
    assert current["metadata_format"] == "format1"
    assert current["metadata"] == {"keywords": [], "labels": [], "sortKeys": {}}
    if opaque == {}:
        assert current["versions"][0]["revision_hash"] == old_revision
        assert current["versions"][0]["approval"]["state"] == "approved"
    else:
        assert current["versions"][0]["approval"]["state"] == "revoked"
    _validate_response("DshPluginResponse", {"request_id": "canonical", "plugin": current})


@pytest.mark.parametrize("invalid_display", ["malformed_icon", "unsortable_version"])
def test_invalid_index_refresh_retains_catalog_but_blocks_old_admission(tmp_path, invalid_display):
    _database, registry, source, content = _approved_registry(tmp_path)
    catalog = registry.list_plugins()
    plugin = catalog[0]
    snapshot = registry.resolve_admission([{"plugin_id": plugin["id"], "version": "1.2.0", "expected_revision": plugin["versions"][0]["revision_hash"]}])
    assert registry.revalidate_admission(snapshot) == snapshot
    document = json.loads(content[0])
    if invalid_display == "malformed_icon":
        document["plugins"][0]["icon"] = "https://["
    else:
        document["plugins"][0]["versions"].append({"version": "9007199254740992.0.0", "publishTimestamp": 10, "source": {"type": "npm"}})
    content[0] = json.dumps(document).encode()
    with pytest.raises(DSHPluginRegistryError) as failed:
        registry.refresh_source(source["id"], actor_id="admin", reason="rejected index", request_id="invalid-display")
    assert failed.value.code == "invalid_index"
    after = registry.list_sources()[0]
    assert after["last_status"] == "failed" and after["last_error"]
    assert registry.list_plugins() == catalog
    with pytest.raises(DSHPluginRegistryError) as rejected:
        registry.revalidate_admission(snapshot)
    assert rejected.value.code == "source_not_ready"
    content[0] = _index()
    registry.refresh_source(source["id"], actor_id="admin", reason="valid again", request_id="recovered-display")
    recovered = registry.list_plugins()[0]
    assert recovered["versions"] == plugin["versions"]
    assert recovered["metadata"] == plugin["metadata"]
    assert registry.list_sources()[0]["last_status"] == "ready"
    assert registry.revalidate_admission(snapshot) == snapshot
