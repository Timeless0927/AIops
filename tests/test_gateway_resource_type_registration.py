"""Resource-type registration through public interfaces and real SQLite."""
from __future__ import annotations

import copy
import sqlite3

import pytest

from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.resource_types import ResourceTypes, ResourceTypeError
from dsh_gateway_fixtures import gateway_state


def specification():
    return {
        "type_id": "synthetic.netdevice", "version": 1, "location": "provider",
        "discovery": "manual", "environment_source": "binding",
        "identity_schema": {"type": "object", "additionalProperties": False,
                            "properties": {"device": {"type": "string", "minLength": 1},
                                           "site": {"type": "string", "minLength": 1, "enum": ["east", "west"]}},
                            "required": ["device", "site"]},
        "identity_key": ["device", "site"], "fingerprint_projection": "baseline_v1",
        "fingerprint_fields": [], "instance_anchor": "metadata.serial",
        "display": {"label": "网络设备", "icon": "network", "category": "网络",
                    "title": "{identity.site} / {identity.device}",
                    "subtitle": "{team_name} / {service_name} / {environment}",
                    "list_fields": [{"field": "identity.device", "label": "Device", "format": "mono"}],
                    "detail_fields": []},
    }


def register(registry, **changes):
    return registry.register(specification=specification(), actor_id="admin", fresh_auth_ref="auth:draft",
                             reason="登记设备", request_id="register", **changes)


def enable(registry, spec=None):
    value = registry.register(specification=spec or specification(), actor_id="admin",
                              fresh_auth_ref="auth:draft", reason="登记", request_id="draft")
    for state in ("approved", "enabled"):
        value = registry.transition(value["type_revision"], state=state, expected_seq=value["seq"],
                                    actor_id="admin", fresh_auth_ref="auth:approval",
                                    reason=state, request_id=state)
    return value


def test_registration_lifecycle_frozen_content_and_audit(tmp_path):
    state = gateway_state(tmp_path)
    registry = ResourceTypes(state.database, clock=lambda: state.now[0])
    spec = specification()
    draft = registry.register(specification=spec, actor_id="admin", fresh_auth_ref="auth:draft",
                              reason="登记", request_id="draft")
    spec["display"]["label"] = "caller mutation"
    assert draft["type_revision"] == "synthetic.netdevice@1"
    assert draft["display"]["label"] == "网络设备"
    assert len(registry.list(enabled_only=True)) == 1  # seeded revision only
    with pytest.raises(ResourceTypeError, match="separate fresh"):
        registry.transition(draft["type_revision"], state="approved", expected_seq=1, actor_id="admin",
                            fresh_auth_ref="auth:draft", reason="approve", request_id="bad-approval")
    assert registry.get(draft["type_revision"])["seq"] == 1
    current = draft
    for next_state in ("approved", "enabled", "disabled", "enabled", "revoked"):
        current = registry.transition(current["type_revision"], state=next_state, expected_seq=current["seq"],
                                      actor_id="admin", fresh_auth_ref="auth:approval", reason=next_state,
                                      request_id=next_state)
    assert [e["state"] for e in current["events"]] == ["draft", "approved", "enabled", "disabled", "enabled", "revoked"]
    assert all(e["actor_id"] == "admin" and e["reason"] and e["fresh_auth_ref"] for e in current["events"])
    with pytest.raises(ResourceTypeError) as exc:
        registry.transition(current["type_revision"], state="enabled", expected_seq=6, actor_id="admin",
                            fresh_auth_ref="auth:later", reason="revive", request_id="revive")
    assert exc.value.code == "invalid_transition"
    with pytest.raises(ResourceTypeError) as exc:
        register(registry)
    assert exc.value.code == "resource_type_conflict"
    v2 = specification()
    v2["version"] = 2
    assert registry.register(specification=v2, actor_id="admin", fresh_auth_ref="auth:v2",
                             reason="新版本", request_id="v2")["type_revision"] == "synthetic.netdevice@2"
    audits = GatewayAudit(state.database).recent()
    rows = [e for e in audits if e["target_type"] == "resource-type"]
    assert len(rows) == 7
    assert {e["request_id"] for e in rows}.isdisjoint({"bad-approval", "revive"})
    with state.database.connect() as conn:
        for sql in ("UPDATE resource_types SET version=9", "DELETE FROM resource_types",
                    "UPDATE resource_type_events SET reason='changed'", "DELETE FROM resource_type_events"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)


@pytest.mark.parametrize("path,value", [
    (("version",), True), (("fingerprint_projection",), "legacy_k8s_v1"),
    (("fingerprint_fields",), ["device"]), (("environment_source",), "cluster"),
    (("identity_key",), []), (("identity_key",), ["device", "device"]),
    (("identity_schema", "additionalProperties"), True),
    (("identity_schema", "required"), ["device"]),
    (("identity_schema", "properties", "site", "type"), "integer"),
    (("identity_schema", "properties", "site", "minLength"), True),
    (("identity_schema", "properties", "site", "enum"), [True, 1]),
    (("identity_schema", "properties", "site", "pattern"), "["),
    (("display", "icon"), "https://evil/icon.svg"),
    (("display", "title"), "{identity.device.__class__}"),
    (("display", "title"), "{identity.device!r}"),
    (("display", "title"), "{identity.device:>10}"),
    (("display", "detail_fields"), [{"field": "environment", "label": "x", "format": "text"}] * 21),
    (("display", "label"), "X" * 9000),
    (("instance_anchor",), "a.b.c.d.e.f.g"),
])
def test_registration_invalid_spec_is_not_persisted(tmp_path, path, value):
    state = gateway_state(tmp_path)
    registry = ResourceTypes(state.database)
    spec = specification()
    target = spec
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ResourceTypeError):
        registry.register(specification=spec, actor_id="admin", fresh_auth_ref="fresh",
                          reason="invalid", request_id="invalid")
    assert len(registry.list()) == 1


def test_registration_identity_is_complete_and_strict(tmp_path):
    registry = ResourceTypes(gateway_state(tmp_path).database)
    value = register(registry)
    assert registry.validate_identity(value, {"device": "设备-a", "site": "east"}) == {"device": "设备-a", "site": "east"}
    for identity in ({}, {"device": "a"}, {"device": "a", "site": "east", "other": "b"},
                     {"device": True, "site": "east"}, {"device": 1, "site": "east"},
                     {"device": "", "site": "east"}, {"device": " ", "site": "east"},
                     {"device": "a", "site": "north"}):
        with pytest.raises(ResourceTypeError):
            registry.validate_identity(value, identity)


def test_registration_stale_transition_and_atomic_audit_failure(tmp_path):
    state = gateway_state(tmp_path)
    registry = ResourceTypes(state.database)
    current = enable(registry)
    with pytest.raises(ResourceTypeError) as exc:
        registry.transition(current["type_revision"], state="disabled", expected_seq=2, actor_id="admin",
                            fresh_auth_ref="fresh", reason="stale", request_id="stale")
    assert exc.value.code == "resource_type_conflict"
    with state.database.connect() as conn:
        conn.execute("CREATE TRIGGER fail_type_audit BEFORE INSERT ON admin_audit "
                     "WHEN NEW.target_type='resource-type' BEGIN SELECT RAISE(ABORT,'audit failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match="audit failed"):
        registry.transition(current["type_revision"], state="disabled", expected_seq=3, actor_id="admin",
                            fresh_auth_ref="fresh", reason="disable", request_id="disable")
    assert registry.get(current["type_revision"])["seq"] == 3
    spec = copy.deepcopy(specification())
    spec["version"] = 2
    with pytest.raises(sqlite3.IntegrityError, match="audit failed"):
        registry.register(specification=spec, actor_id="admin", fresh_auth_ref="fresh",
                          reason="new", request_id="new")
    assert len(registry.list()) == 2
