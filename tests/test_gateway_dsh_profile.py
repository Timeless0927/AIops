"""Profile manifest admission consumes the real plugin registry interface."""

import json

import pytest

from apps.aiops_k8s_gateway.dsh_plugin_registry import DSHPluginRegistry
from apps.aiops_k8s_gateway.dsh_profile import DshProfileAdmission
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase


def test_trusted_builtin_manifest_revalidates_real_empty_snapshot(tmp_path):
    registry = DSHPluginRegistry(GatewayDatabase(tmp_path / "gateway.db"))
    snapshot = registry.resolve_admission([])
    manifest = tmp_path / "profile.json"
    manifest.write_text(json.dumps({"profile_digest": "a" * 64, "admission_snapshot": snapshot}))
    admission = DshProfileAdmission(str(manifest), registry)
    assert admission() == "a" * 64
    value = json.loads(manifest.read_text())
    value["admission_snapshot"]["snapshot_digest"] = "b" * 64
    manifest.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        admission()


def test_manifest_reloads_and_rejects_untrusted_or_unavailable_configuration(tmp_path):
    registry = DSHPluginRegistry(GatewayDatabase(tmp_path / "gateway.db"))
    manifest = tmp_path / "profile.json"
    for value in ({"profile_digest": "bad", "admission_snapshot": registry.resolve_admission([])},
                  {"profile_digest": "a" * 64, "admission_snapshot": {}, "browser_override": True}):
        manifest.write_text(json.dumps(value))
        with pytest.raises(ValueError):
            DshProfileAdmission(str(manifest), registry)()
    with pytest.raises(ValueError):
        DshProfileAdmission("", registry)()


def test_read_manifest_is_file_only_while_caller_holds_sqlite_write_transaction(tmp_path):
    database = GatewayDatabase(tmp_path / "gateway.db")
    registry = DSHPluginRegistry(database)
    snapshot = registry.resolve_admission([])
    manifest = tmp_path / "profile.json"
    manifest.write_text(json.dumps({"profile_digest": "a" * 64, "admission_snapshot": snapshot}))
    admission = DshProfileAdmission(str(manifest), registry)
    with database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert admission.read_manifest() == ("a" * 64, snapshot)
        assert registry.revalidate_admission_in(conn, snapshot) == snapshot
        assert conn.in_transaction
        conn.rollback()
    assert admission() == "a" * 64


def test_manifest_consumes_shared_deadline_before_read_and_after_parse(tmp_path, monkeypatch):
    manifest = tmp_path / "bounded.json"
    value = {"profile_digest": "a" * 64, "admission_snapshot": {"plugins": [], "snapshot_digest": "b" * 64}}
    manifest.write_text(json.dumps(value))
    ticks = [0.0]
    admission = DshProfileAdmission(str(manifest), None)
    assert admission.read_manifest(deadline=1, monotonic=lambda: ticks[0]) == (value["profile_digest"], value["admission_snapshot"])
    loads = json.loads
    def delayed_loads(raw):
        ticks[0] = 1
        return loads(raw)
    monkeypatch.setattr(json, "loads", delayed_loads)
    with pytest.raises(ValueError):
        admission.read_manifest(deadline=1, monotonic=lambda: ticks[0])
    manifest.unlink()
    with pytest.raises(ValueError) as rejected:
        admission.read_manifest(deadline=1, monotonic=lambda: ticks[0])
    assert "deadline" in str(rejected.value.__cause__)
