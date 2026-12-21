"""Generic target lifecycle, exact frozen scope and legacy adapter boundary."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace

import pytest

from aiops.contracts.dsh import canonical_json
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.resource_catalog import ResourceCatalogError
from apps.aiops_k8s_gateway.resource_targets import ResourceTargets, ResourceTargetError
from apps.aiops_k8s_gateway.resource_types import ResourceTypes, ResourceTypeError
from dsh_gateway_fixtures import gateway_state
from test_gateway_resource_type_registration import enable, specification
from test_gateway_resource_types import v69_catalog
from apps.aiops_k8s_gateway.resource_authorization import ResourceAuthorization
from apps.aiops_k8s_gateway.resource_catalog import ResourceCatalog
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments


def setup(tmp_path):
    state = gateway_state(tmp_path)
    types = ResourceTypes(state.database, clock=lambda: state.now[0])
    enable(types)
    targets = ResourceTargets(state.database, state.catalog, clock=lambda: state.now[0])
    return state, types, targets


def register(state, targets, **changes):
    args = dict(resource_type="synthetic.netdevice@1", identity={"device": "设备-a", "site": "east"},
                environment="prod", service_id=state.service_id, actor_id=state.users["admin"],
                fresh_auth_ref="fresh:manual", reason="登记设备", request_id="manual")
    return targets.register(**(args | changes))


def test_target_baseline_authorization_and_no_builtin_io(tmp_path):
    state, _, targets = setup(tmp_path)
    target = register(state, targets)
    session = state.session()
    with state.database.connect() as conn:
        actual = state.authorization.resource_target_in(conn, target["target_id"])
        assert actual == target
        assert set(actual) == {"target_id", "resource_type", "identity", "environment",
                               "service_id", "team_id", "binding_id", "binding_revision"}
        assert type(actual["binding_revision"]) is int
        # Independent expected baseline projection includes the entire binding, identity and environment.
        expected = {"target_id": target["target_id"], "resource_type": "synthetic.netdevice@1",
                    "identity": {"site": "east", "device": "设备-a"}, "environment": "prod",
                    "service_id": state.service_id, "team_id": state.team_id,
                    "binding_id": target["binding_id"], "binding_revision": 1}
        assert state.authorization.fingerprint_in(conn, target["target_id"]) == hashlib.sha256(canonical_json(expected)).hexdigest()
        stored = conn.execute("SELECT * FROM deployment_targets WHERE id=?", (target["target_id"],)).fetchone()
        assert stored["identity_json"] == '{"device":"设备-a","site":"east"}'
        assert stored["identity_key"] == hashlib.sha256('["设备-a","east"]'.encode()).hexdigest()
        assert all(stored[name] is None for name in ("candidate_id", "cluster_id", "namespace", "workload_kind", "workload_name"))
        projected = ResourceTargets.list_in(conn, team_ids={state.team_id})
        generic = next(x for x in projected if x["target_id"] == target["target_id"])
        assert generic["context"] == {"team_name": "Payments", "service_name": "Checkout"}
        assert ResourceTargets.view_in(conn, target["target_id"]) == generic
        assert ResourceTargets.list_in(conn, team_ids=set()) == []
    scope = state.authorization.authorize_resource_read(session, target["target_id"], request_id="generic-read")
    assert (scope.resource_type_revision, scope.environment, scope.identity) == (
        "synthetic.netdevice@1", "prod", {"device": "设备-a", "site": "east"})
    assert (scope.cluster_id, scope.namespace, scope.workload_kind, scope.workload_name) == (None,) * 4
    for user in ("bob", "admin"):
        with pytest.raises(ResourceReadError) as error:
            state.authorization.authorize_resource_read(state.session(user), target["target_id"], request_id="denied")
        assert error.value.code == "not_found"
    with state.database.connect() as conn:
        command_count = conn.execute("SELECT count(*) FROM connector_commands").fetchone()[0]
    with pytest.raises(ResourceReadError) as error:
        state.reads.read_deployment_status(scope, "generic-builtin")
    assert error.value.code == "resource_type_unsupported"
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands").fetchone()[0] == command_count
    for changed in (replace(scope, environment="staging"), replace(scope, resource_type_revision="synthetic.netdevice@2")):
        with state.database.connect() as conn, pytest.raises(ResourceReadError) as error:
            state.authorization.revalidate_in(conn, changed)
        assert error.value.code == "scope_changed"


def test_target_identity_unique_frozen_and_retirement(tmp_path):
    state, types, targets = setup(tmp_path)
    target = register(state, targets)
    with pytest.raises(ResourceTargetError) as error:
        register(state, targets, identity={"site": "east", "device": "设备-a"}, environment="dev")
    assert error.value.code == "resource_target_conflict"
    spec = specification()
    spec["version"] = 2
    enable(types, spec)
    other = register(state, targets, resource_type="synthetic.netdevice@2")
    assert other["target_id"] != target["target_id"]
    scope = state.authorization.authorize_resource_read(state.session(), target["target_id"], request_id="freeze")
    retired = targets.retire(target["target_id"], actor_id="admin", fresh_auth_ref="fresh:retire",
                              reason="退役", request_id="retire")
    assert retired == {"target_id": target["target_id"], "retired_at": state.now[0]}
    with state.database.connect() as conn:
        assert state.authorization.resource_target_in(conn, target["target_id"]) is None
        assert ResourceTargets.view_in(conn, target["target_id"]) is None
        assert state.authorization.fingerprint_in(conn, target["target_id"]) is None
        assert conn.execute("SELECT count(*) FROM resource_bindings WHERE id=?", (target["binding_id"],)).fetchone()[0] == 1
        with pytest.raises(ResourceReadError) as error:
            state.authorization.revalidate_in(conn, scope)
        assert error.value.code == "scope_changed"
    with pytest.raises(ResourceTargetError):
        register(state, targets)
    with pytest.raises(ResourceTargetError):
        targets.retire(target["target_id"], actor_id="admin", fresh_auth_ref="fresh",
                       reason="again", request_id="again")
    assert [x for x in GatewayAudit(state.database).recent() if x["action"] == "resource_target_retire"][0]["after"]["fresh_auth_ref"] == "fresh:retire"


@pytest.mark.parametrize("next_state", ["disabled", "revoked"])
def test_target_type_gating_and_no_implicit_revision_upgrade(tmp_path, next_state):
    state, types, targets = setup(tmp_path)
    target = register(state, targets)
    session = state.session()
    scope = state.authorization.authorize_resource_read(session, target["target_id"], request_id="freeze")
    types.transition("synthetic.netdevice@1", state=next_state, expected_seq=3, actor_id="admin",
                     fresh_auth_ref="fresh", reason=next_state, request_id=next_state)
    with state.database.connect() as conn:
        assert state.authorization.resource_target_in(conn, target["target_id"]) is None
        with pytest.raises(ResourceReadError) as error:
            state.authorization.revalidate_in(conn, scope)
        assert error.value.code == "scope_changed"
    with pytest.raises(ResourceReadError):
        state.authorization.authorize_resource_read(session, target["target_id"], request_id="new")
    with pytest.raises(ResourceTargetError):
        register(state, targets, identity={"device": "new", "site": "east"})
    if next_state == "disabled":
        types.transition("synthetic.netdevice@1", state="enabled", expected_seq=4, actor_id="admin",
                         fresh_auth_ref="fresh", reason="enable", request_id="enable")
        with state.database.connect() as conn:
            assert state.authorization.revalidate_in(conn, scope).binding_fingerprint == scope.binding_fingerprint


def test_target_legacy_hash_environment_and_enabled_gates(tmp_path):
    state = gateway_state(tmp_path)
    session = state.session()
    scope = state.authorization.authorize_resource_read(session, state.target_id, request_id="freeze")
    with state.database.connect() as conn:
        legacy = state.catalog.read_target_in(conn, state.target_id)
        assert state.authorization.fingerprint_in(conn, state.target_id) == hashlib.sha256(canonical_json(legacy)).hexdigest()
        conn.execute("UPDATE clusters SET environment='staging'")
        assert state.authorization.fingerprint_in(conn, state.target_id) == scope.binding_fingerprint
        with pytest.raises(ResourceReadError) as error:
            state.authorization.revalidate_in(conn, scope)
        assert error.value.code == "scope_changed"
    types = ResourceTypes(state.database)
    types.transition("k8s.deployment@1", state="disabled", expected_seq=3, actor_id="admin",
                     fresh_auth_ref="fresh", reason="disable", request_id="disable")
    with state.database.connect() as conn:
        assert state.authorization.resource_target_in(conn, state.target_id) is None


@pytest.mark.parametrize("sql", [
    "UPDATE services SET active=0", "UPDATE teams SET active=0",
])
def test_target_inactive_binding_not_readable(tmp_path, sql):
    state, _, targets = setup(tmp_path)
    target = register(state, targets)
    with state.database.connect() as conn:
        conn.execute(sql)
        assert state.authorization.resource_target_in(conn, target["target_id"]) is None


def test_target_binding_revision_invalidates_frozen_baseline(tmp_path):
    state, _, targets = setup(tmp_path)
    target = register(state, targets)
    scope = state.authorization.authorize_resource_read(state.session(), target["target_id"], request_id="freeze")
    state.catalog.correct_binding(binding_id=target["binding_id"], service_id=state.service_id,
                                  actor_id="admin", reason="reconfirm", request_id="rebind")
    with state.database.connect() as conn:
        assert state.authorization.fingerprint_in(conn, target["target_id"]) != scope.binding_fingerprint
        with pytest.raises(ResourceReadError) as error:
            state.authorization.revalidate_in(conn, scope)
        assert error.value.code == "scope_changed"


def test_target_invalid_and_audit_failure_roll_back_binding_and_target(tmp_path):
    state, _, targets = setup(tmp_path)
    for change in ({"identity": {"device": True, "site": "east"}}, {"environment": True},
                   {"service_id": "missing"}, {"resource_type": "k8s.deployment@1"}):
        with pytest.raises((ResourceTargetError, ResourceTypeError, ResourceCatalogError)):
            register(state, targets, **change)
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM deployment_targets WHERE identity_json IS NOT NULL").fetchone()[0] == 0
        conn.execute("CREATE TRIGGER fail_target_audit BEFORE INSERT ON admin_audit "
                     "WHEN NEW.target_type='resource-target' BEGIN SELECT RAISE(ABORT,'audit failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match="audit failed"):
        register(state, targets)
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM deployment_targets").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM resource_bindings").fetchone()[0] == 1
        conn.execute("DROP TRIGGER fail_target_audit")
    target = register(state, targets)
    with state.database.connect() as conn:
        conn.execute("CREATE TRIGGER fail_target_audit BEFORE INSERT ON admin_audit "
                     "WHEN NEW.target_type='resource-target' BEGIN SELECT RAISE(ABORT,'audit failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match="audit failed"):
        targets.retire(target["target_id"], actor_id="admin", fresh_auth_ref="fresh", reason="retire", request_id="retire")
    with state.database.connect() as conn:
        assert state.authorization.resource_target_in(conn, target["target_id"]) is not None


def test_target_alert_frozen_dictionary_rejects_equal_number_with_wrong_type(v69_catalog):
    database, expected, _ = v69_catalog
    auth = ResourceAuthorization(database, ResourceCatalog(database), ConnectorEnrollments(database),
                                 clock=lambda: expected["now"])
    sample = expected["samples"]["live"]
    with database.connect() as conn:
        assert auth.authorize_alert_read_in(conn, sample["investigation_id"]).binding_fingerprint == sample["frozen"]["sha256"]
        frozen = dict(sample["frozen"]["value"])
        frozen["binding_revision"] = 1.0
        assert frozen == sample["frozen"]["value"]  # ordinary dict equality would accept this drift
        conn.execute("UPDATE dsh_investigations SET target_snapshot_json=? WHERE investigation_id=?",
                     (json.dumps(frozen), sample["investigation_id"]))
        with pytest.raises(ResourceReadError) as error:
            auth.authorize_alert_read_in(conn, sample["investigation_id"])
        assert error.value.code == "scope_changed"
