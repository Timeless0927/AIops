"""Internal preflight facts through real authorization and synthetic Command I/O."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import json

import pytest

from aiops.contracts.governed_action import AUTOMATION_EXECUTION_AVAILABLE, action_hash, validate
from apps.aiops_k8s_gateway import incident, tool_access_schema  # noqa: F401 - real predecessor schema
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from apps.aiops_k8s_gateway.resource_types import ResourceTypes
from dsh_gateway_fixtures import deployment, gateway_state
from test_governed_action_contract import samples


@pytest.fixture
def restart_observation(preflight):
    state, scope, raw = preflight
    frozen = deepcopy(samples()['GovernedFrozenAction'])
    frozen['target'].update(target_id=scope.deployment_target_id, identity=scope.identity)
    frozen['binding_fingerprint'] = scope.binding_fingerprint
    execution = {'id': frozen['execution_id'], 'target_id': scope.deployment_target_id,
                 'command_id': 'historical-mutation-command', 'frozen_action_json': frozen,
                 'action_hash': action_hash(frozen)}
    raw['spec']['template']['metadata'] = {'annotations': {'aiops.dev/restart-request-id': execution['id'],
                                                          'secret': 'annotation-secret'}}
    raw['status'].update(readyReplicas=2, availableReplicas=2, unavailableReplicas=0)
    return state, scope, raw, execution


def test_restart_outcome_is_a_current_authorized_observation_not_execution_proof(restart_observation):
    state, scope, raw, execution = restart_observation
    observed = state.reads.read_restart_outcome(execution, authorized_scope=scope, request_id='restart-outcome')
    assert observed['uid'] == 'uid-checkout' and observed['rollout_settled'] is True
    assert observed['annotation'] == execution['id']
    assert observed['command_id'] == execution['command_id']
    command = state.commands.get(observed['fact_refs'][0])
    assert command['action'] == 'get_resource' and command['status'] == 'succeeded'
    assert command['parameters'] == {'resource_kind': 'deployments', 'name': 'checkout', 'output': 'json'}
    assert {row['action'] for row in audits(state, 'restart-outcome')} >= {'resource_read_queue', 'resource_read_deliver'}
    assert all(secret not in json.dumps(observed) for secret in ('annotation-secret', 'env-secret', 'cessation'))
    raw['spec']['template']['metadata']['annotations']['aiops.dev/restart-request-id'] = 'unrelated-secret'
    assert state.reads.read_restart_outcome(execution, authorized_scope=scope, request_id='other')['annotation'] is None


@pytest.mark.parametrize('change', ['missing', 'annotation', 'rollout', 'identity', 'truncated'])
def test_restart_outcome_incomplete_or_untrusted_results_never_deliver(restart_observation, change):
    state, scope, raw, execution = restart_observation
    if change == 'missing':
        del raw['status']['observedGeneration']
    elif change == 'annotation':
        raw['spec']['template']['metadata']['annotations'] = []
    elif change == 'rollout':
        raw['status']['replicas'] = True
    elif change == 'identity':
        raw['metadata']['name'] = 'other'
    else:
        state.reads = ResourceReads(state.database, state.authorization, state.commands,
            wait_for_result=lambda command_id: state.finish_read(command_id, result={
                'status': 'succeeded', 'stdout': json.dumps(raw), 'stderr': '', 'exit_code': 0,
                'truncated': True, 'error_code': None, 'error_message': None}))
    with pytest.raises(ResourceReadError, match='Invalid|failed'):
        state.reads.read_restart_outcome(execution, authorized_scope=scope, request_id='invalid-outcome')
    assert not any(row['action'] == 'resource_read_deliver' for row in audits(state, 'invalid-outcome'))


@pytest.mark.parametrize('change', ['uid', 'replicas', 'generation', 'deleting', 'annotation_absent'])
def test_restart_outcome_observes_unsettled_or_unattributed_state(restart_observation, change):
    state, scope, raw, execution = restart_observation
    if change == 'uid':
        raw['metadata']['uid'] = 'replacement-uid'
    elif change == 'replicas':
        raw['status']['replicas'] = 3
    elif change == 'generation':
        raw['status']['observedGeneration'] = 2
    elif change == 'deleting':
        raw['metadata']['deletionTimestamp'] = '2026-11-10T00:00:00Z'
    else:
        del raw['spec']['template']['metadata']['annotations']
    observed = state.reads.read_restart_outcome(execution, authorized_scope=scope, request_id='unsettled')
    if change == 'uid':
        assert observed['uid'] == 'replacement-uid'  # Actions compares the frozen UID.
    elif change == 'annotation_absent':
        assert observed['annotation'] is None
    else:
        assert observed['rollout_settled'] is False


@pytest.mark.parametrize('stage', ['before_queue', 'before_delivery'])
def test_restart_outcome_rechecks_current_read_authority(restart_observation, stage):
    state, scope, raw, execution = restart_observation
    def revoke():
        with state.database.connect() as conn:
            conn.execute("UPDATE role_bindings SET active=0 WHERE role='sre'")
    if stage == 'before_queue':
        revoke()
    else:
        def finish(command_id):
            command = state.finish_read(command_id, data=raw)
            revoke()
            return command
        state.reads = ResourceReads(state.database, state.authorization, state.commands, wait_for_result=finish)
    before = command_count(state)
    with pytest.raises(ResourceReadError):
        state.reads.read_restart_outcome(execution, authorized_scope=scope, request_id='revoked-outcome')
    assert command_count(state) == before + int(stage == 'before_delivery')
    assert not any(row['action'] == 'resource_read_deliver' for row in audits(state, 'revoked-outcome'))


@pytest.fixture
def preflight(tmp_path):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="authorize")
    raw = deployment()
    raw["spec"].update(paused=False, replicas=2)
    state.reads = ResourceReads(state.database, state.authorization, state.commands,
        clock=lambda: state.now[0], fact_id=lambda: "preflight-1",
        wait_for_result=lambda command_id: state.finish_read(command_id, data=raw))
    return state, scope, raw


def audits(state, request_id):
    return [row for row in GatewayAudit(state.database).recent() if row["request_id"] == request_id]


def command_count(state):
    with state.database.connect() as conn:
        return conn.execute("SELECT count(*) FROM connector_commands "
                            "WHERE json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0]


def test_preflight_is_exact_bounded_current_fact_and_keeps_command_audit(preflight):
    state, scope, raw = preflight
    before = deepcopy(raw)
    fact = state.reads.read_action_preflight(scope, "preflight")
    assert validate("GovernedPreflightFact", fact) == fact
    assert fact == {
        "schema": "governed_preflight_fact.v1", "fact_id": "preflight-1", "command_ref": fact["command_ref"],
        "target_id": state.target_id, "resource_type_revision": "k8s.deployment@1",
        "identity": {"cluster_id": "cluster-test", "namespace": "shop",
                     "workload_kind": "Deployment", "workload_name": "checkout"},
        "environment": scope.environment, "binding_fingerprint": scope.binding_fingerprint,
        "observed_at": datetime.fromtimestamp(state.now[0], timezone.utc).isoformat().replace("+00:00", "Z"),
        "gaps": [], "data": {"uid": "uid-checkout", "resource_version": "41", "generation": 3,
            "observed_generation": 3, "paused": False, "desired_replicas": 2, "updated_replicas": 2,
            "ready_replicas": 1, "available_replicas": 1, "unavailable_replicas": 1},
    }
    command = state.commands.get(fact["command_ref"])
    assert command["parameters"] == {"resource_kind": "deployments", "name": "checkout", "output": "json"}
    assert (command["action"], command["cluster_id"], command["namespace"], command["status"]) == (
        "get_resource", "cluster-test", "shop", "succeeded")
    rows = audits(state, "preflight")
    assert {row["action"] for row in rows} >= {"resource_read_queue", "resource_read_deliver"}
    assert all(row["actor_id"] == scope.actor_id for row in rows)
    assert all(row["after"]["command_ref"] == fact["command_ref"] for row in rows
               if row["target_type"] == "resource_read")
    encoded = json.dumps([fact, rows])
    assert all(secret not in encoded for secret in ("env-secret", "annotation-secret", "connector-test-secret"))
    assert raw == before and AUTOMATION_EXECUTION_AVAILABLE is False


def test_spec_differences_survive_identical_metadata_status_and_zero_desired(preflight):
    state, scope, raw = preflight
    original = state.reads.read_action_preflight(scope, "original")
    raw["spec"].update(paused=True, replicas=0)
    changed = state.reads.read_action_preflight(scope, "changed")
    assert original["data"] | {"paused": True, "desired_replicas": 0} == changed["data"]
    assert changed["data"]["ready_replicas"] == 1  # Facts do not decide eligibility.
    del raw["status"]["replicas"]  # Observed replicas is neither desired nor a required preflight field.
    assert state.reads.read_action_preflight(scope, "no-observed-replicas")["data"] == changed["data"]
    raw["status"]["observedGeneration"] = 1
    assert state.reads.read_action_preflight(scope, "unobserved-generation")["data"]["observed_generation"] == 1


def test_existing_connector_exact_json_producer_retains_preflight_fields(preflight, monkeypatch):
    from apps.cluster_connector import kubectl_executor
    from apps.cluster_connector.command_worker import execute_read_command

    state, scope, raw = preflight
    def read_json(envelope, **kwargs):
        assert envelope.argv == ("kubectl", "get", "deployments", "checkout", "--namespace", "shop", "--output", "json")
        assert envelope.output_limit_bytes == 1024 * 1024 and envelope.action_type == "read"
        assert kwargs["connector_cluster_id"] == "cluster-test" and kwargs["allowed_namespaces"] == {"shop"}
        return kubectl_executor.RawReadResult(status="succeeded", stdout=json.dumps(raw), exit_code=0)
    monkeypatch.setattr(kubectl_executor, "execute_read_json", read_json)
    def result(command_id):
        produced = execute_read_command(state.commands.get(command_id), connector_id="connector-test",
                                       cluster_id="cluster-test", allowed_namespaces={"shop"})
        assert json.loads(produced["stdout"])["spec"]["paused"] is False
        assert json.loads(produced["stdout"])["spec"]["replicas"] == 2
        return state.finish_read(command_id, result=produced)
    reads = ResourceReads(state.database, state.authorization, state.commands,
                          clock=lambda: state.now[0], wait_for_result=result)
    fact = reads.read_action_preflight(scope, "existing-producer")
    assert fact["data"]["desired_replicas"] == 2 and fact["data"]["paused"] is False


@pytest.mark.parametrize("path", [
    "metadata.uid", "metadata.resourceVersion", "metadata.generation", "spec.paused", "spec.replicas",
    "status.observedGeneration", "status.updatedReplicas", "status.readyReplicas",
    "status.availableReplicas", "status.unavailableReplicas",
])
def test_missing_required_live_value_is_never_defaulted(preflight, path):
    state, scope, raw = preflight
    section, key = path.split(".")
    del raw[section][key]
    with pytest.raises(ResourceReadError) as error:
        state.reads.read_action_preflight(scope, "missing")
    assert error.value.code == "resource_read_failed"
    assert error.value.command_ref is not None and not error.value.pending
    assert {row["action"] for row in audits(state, "missing")} >= {"resource_read_denied"}
    assert not any(row["action"] == "resource_read_deliver" for row in audits(state, "missing"))


@pytest.mark.parametrize("path,value", [
    ("metadata.uid", ""), ("metadata.resourceVersion", 41), ("metadata.generation", True),
    ("status.observedGeneration", 3.0), ("spec.paused", "false"), ("spec.paused", 0),
    ("spec.replicas", None), ("spec.replicas", -1), ("status.readyReplicas", True),
    ("status.availableReplicas", 2147483648), ("status.unavailableReplicas", float("nan")),
    ("metadata.namespace", "other"), ("metadata.name", "other"),
    ("metadata.uid", "Bearer secret-token"),
])
def test_malformed_or_wrong_identity_live_values_are_rejected(preflight, path, value):
    state, scope, raw = preflight
    section, key = path.split(".")
    raw[section][key] = value
    with pytest.raises(ResourceReadError) as error:
        state.reads.read_action_preflight(scope, "malformed")
    assert error.value.code == "resource_read_failed"
    assert not any(row["action"] == "resource_read_deliver" for row in audits(state, "malformed"))


@pytest.mark.parametrize("field,value", [
    ("apiVersion", "v1"), ("kind", "DeploymentList"), ("spec", None), ("status", []), ("metadata", None),
])
def test_preflight_requires_one_complete_deployment_object(preflight, field, value):
    state, scope, raw = preflight
    raw[field] = value
    with pytest.raises(ResourceReadError) as error:
        state.reads.read_action_preflight(scope, "wrong-object")
    assert error.value.code == "resource_read_failed"


@pytest.mark.parametrize("change", [
    {"truncated": True}, {"exit_code": False}, {"stdout": "not json"},
    {"stdout": " " * (1024 * 1024 + 1)}, {"status": "failed"},
])
def test_preflight_reuses_complete_command_result_checks(preflight, change):
    state, scope, raw = preflight
    def result(command_id):
        command = state.finish_read(command_id, data=raw)
        command["result"].update(change)
        return command
    reads = ResourceReads(state.database, state.authorization, state.commands,
                          clock=lambda: state.now[0], wait_for_result=result)
    with pytest.raises(ResourceReadError) as error:
        reads.read_action_preflight(scope, "bad-command")
    assert error.value.code == "resource_read_failed"
    assert error.value.command_ref is not None
    assert not any(row["action"] == "resource_read_deliver" for row in audits(state, "bad-command"))


@pytest.mark.parametrize("change", [{"id": "other"}, {"status": "started"}])
def test_unrelated_or_nonterminal_command_cannot_supply_preflight(preflight, change):
    state, scope, raw = preflight
    def result(command_id):
        return state.finish_read(command_id, data=raw) | change
    reads = ResourceReads(state.database, state.authorization, state.commands,
                          clock=lambda: state.now[0], wait_for_result=result)
    with pytest.raises(ResourceReadError) as error:
        reads.read_action_preflight(scope, "wrong-command")
    assert error.value.code == "resource_read_failed"


@pytest.mark.parametrize("phase", ["queue", "deliver"])
@pytest.mark.parametrize("sql,code", [
    ("DELETE FROM sessions", "unauthorized"),
    ("UPDATE team_memberships SET active=0", "not_found"),
    ("UPDATE resource_bindings SET revision=revision+1", "scope_changed"),
    ("UPDATE clusters SET environment='test'", "scope_changed"),
    ("UPDATE discovery_candidates SET deleted_at=1", "not_found"),
    ("UPDATE deployment_targets SET retired_at=1", "scope_changed"),
    ("UPDATE connector_read_verifications SET status='failed'", "cluster_not_ready"),
])
def test_current_authorization_binding_environment_and_connector_at_both_boundaries(preflight, phase, sql, code):
    state, scope, raw = preflight
    def drift():
        with state.database.connect() as conn:
            conn.execute(sql)
            if "environment" in sql:
                assert scope.environment != "test"
                assert state.authorization.fingerprint_in(conn, state.target_id) == scope.binding_fingerprint
    if phase == "queue":
        drift()
    def result(command_id):
        command = state.finish_read(command_id, data=raw)
        drift()
        return command
    reads = (state.reads if phase == "queue" else ResourceReads(state.database, state.authorization, state.commands,
             clock=lambda: state.now[0], wait_for_result=result))
    with pytest.raises(ResourceReadError) as error:
        reads.read_action_preflight(scope, "drift")
    assert error.value.code == code
    assert command_count(state) == (0 if phase == "queue" else 1)
    assert (error.value.command_ref is None) == (phase == "queue")
    assert not any(row["action"] == "resource_read_deliver" for row in audits(state, "drift"))


@pytest.mark.parametrize("phase", ["queue", "deliver"])
def test_disabled_resource_type_is_rechecked_at_both_boundaries(preflight, phase):
    state, scope, raw = preflight
    def disable():
        types = ResourceTypes(state.database, clock=lambda: state.now[0])
        types.transition("k8s.deployment@1", state="disabled", expected_seq=3,
            actor_id=scope.actor_id, fresh_auth_ref="fresh-disable", reason="test", request_id="disable")
    if phase == "queue":
        disable()
    def result(command_id):
        command = state.finish_read(command_id, data=raw)
        disable()
        return command
    reads = (state.reads if phase == "queue" else ResourceReads(state.database, state.authorization, state.commands,
             clock=lambda: state.now[0], wait_for_result=result))
    with pytest.raises(ResourceReadError) as error:
        reads.read_action_preflight(scope, "type-disabled")
    assert error.value.code == "scope_changed"
    assert command_count(state) == (0 if phase == "queue" else 1)


@pytest.mark.parametrize("change", [
    {"identity": {"cluster_id": "other", "namespace": "shop", "workload_kind": "Deployment", "workload_name": "checkout"}},
    {"resource_type_revision": "k8s.deployment@2"}, {"binding_fingerprint": "0" * 64},
])
def test_frozen_full_identity_type_and_fingerprint_are_not_caller_selectable(preflight, change):
    state, scope, _ = preflight
    with pytest.raises(ResourceReadError) as error:
        state.reads.read_action_preflight(replace(scope, **change), "altered-scope")
    assert error.value.code == "scope_changed" and command_count(state) == 0


def test_callbacks_commit_command_reference_and_denial_audit_in_their_transaction(preflight):
    state, scope, _ = preflight
    def allow(conn):
        assert conn.in_transaction
        conn.execute("UPDATE clusters SET display_name='admitted'")
    def record(conn, command_id):
        assert conn.in_transaction
        assert conn.execute("SELECT id FROM connector_commands WHERE id=?", (command_id,)).fetchone()
        conn.execute("UPDATE clusters SET display_name=?", (command_id,))
    fact = state.reads.read_action_preflight(scope, "callbacks", pre_queue_in=allow, record_command_in=record)
    with state.database.connect() as conn:
        assert conn.execute("SELECT display_name FROM clusters").fetchone()[0] == fact["command_ref"]
    def deny(conn):
        conn.execute("UPDATE clusters SET display_name='denied'")
        return "capability_denied"
    with pytest.raises(ResourceReadError) as error:
        state.reads.read_action_preflight(scope, "denied", pre_queue_in=deny,
            record_command_in=lambda *_args: pytest.fail("denied read must not record Command"))
    assert error.value.code == "capability_denied" and command_count(state) == 1
    with state.database.connect() as conn:
        assert conn.execute("SELECT display_name FROM clusters").fetchone()[0] == "denied"
    assert {row["action"] for row in audits(state, "denied")} == {"resource_read_denied"}


@pytest.mark.parametrize("revoke", [False, True])
def test_fact_callback_is_atomic_with_delivery_and_rechecked_before_success(preflight, revoke):
    state, scope, _ = preflight
    def record(conn, fact):
        assert conn.in_transaction
        conn.execute("UPDATE clusters SET display_name=?", (fact["fact_id"],))
        if revoke:
            conn.execute("UPDATE team_memberships SET active=0")
    if revoke:
        with pytest.raises(ResourceReadError) as error:
            state.reads.read_action_preflight(scope, "fact-callback", record_fact_in=record)
        assert error.value.code == "not_found"
        with state.database.connect() as conn:
            assert conn.execute("SELECT active FROM team_memberships").fetchone()[0] == 1
            assert conn.execute("SELECT display_name FROM clusters").fetchone()[0] != "preflight-1"
        assert not any(row["action"] == "resource_read_deliver" for row in audits(state, "fact-callback"))
    else:
        fact = state.reads.read_action_preflight(scope, "fact-callback", record_fact_in=record)
        with state.database.connect() as conn:
            assert conn.execute("SELECT display_name FROM clusters").fetchone()[0] == fact["fact_id"]


@pytest.mark.parametrize("hook", ["pre_queue", "record_command", "queue_audit"])
def test_callback_and_queue_audit_failure_roll_back_command_and_caller_writes(preflight, monkeypatch, hook):
    state, scope, _ = preflight
    with state.database.connect() as conn:
        original = conn.execute("SELECT display_name FROM clusters").fetchone()[0]
    def allow(conn):
        conn.execute("UPDATE clusters SET display_name='admitted'")
        if hook == "pre_queue":
            raise RuntimeError("callback failed")
    def record(conn, command_id):
        assert conn.execute("SELECT id FROM connector_commands WHERE id=?", (command_id,)).fetchone()
        if hook == "record_command":
            raise RuntimeError("callback failed")
    def audit_fails(*_args):
        raise RuntimeError("audit failed")
    if hook == "queue_audit":
        monkeypatch.setattr(state.authorization, "audit_authorized_in", audit_fails)
    with pytest.raises(RuntimeError):
        state.reads.read_action_preflight(scope, "rollback", pre_queue_in=allow, record_command_in=record)
    assert command_count(state) == 0 and audits(state, "rollback") == []
    with state.database.connect() as conn:
        assert conn.execute("SELECT display_name FROM clusters").fetchone()[0] == original


@pytest.mark.parametrize("hook", ["pre_queue", "record_command"])
def test_callback_authorization_drift_cannot_commit_a_read_command(preflight, hook):
    state, scope, _ = preflight
    def revoke(conn, *_args):
        assert conn.in_transaction
        conn.execute("UPDATE team_memberships SET active=0")
    kwargs = {"pre_queue_in" if hook == "pre_queue" else "record_command_in": revoke}
    with pytest.raises(ResourceReadError) as error:
        state.reads.read_action_preflight(scope, "callback-drift", **kwargs)
    assert error.value.code == "not_found" and command_count(state) == 0
    with state.database.connect() as conn:
        assert conn.execute("SELECT active FROM team_memberships").fetchone()[0] == 1
    assert {row["action"] for row in audits(state, "callback-drift")} == {"resource_read_denied"}


@pytest.mark.parametrize("code", ["resource_read_failed", "connector_read_failed"])
def test_typed_record_failure_preserves_error_and_only_durable_command_refs(preflight, code):
    state, scope, _ = preflight
    failure = ResourceReadError(code, "controlled owner record failure")
    def record(conn, command_id):
        assert conn.execute("SELECT id FROM connector_commands WHERE id=?", (command_id,)).fetchone()
        conn.execute("UPDATE clusters SET display_name='should-roll-back'")
        raise failure
    with pytest.raises(ResourceReadError) as error:
        state.reads.read_action_preflight(scope, "typed-record", record_command_in=record)
    assert error.value is failure and error.value.code == code
    assert str(error.value) == "controlled owner record failure"
    assert error.value.command_ref is None and error.value.pending is False
    assert command_count(state) == 0
    with state.database.connect() as conn:
        assert conn.execute("SELECT display_name FROM clusters").fetchone()[0] != "should-roll-back"
    rows = audits(state, "typed-record")
    assert len(rows) == 1 and rows[0]["action"] == "resource_read_denied"
    assert rows[0]["result"] == code and rows[0]["after"]["command_ref"] is None

    def timeout(_command_id):
        raise ResourceReadError(code, "controlled wait failure")
    reads = ResourceReads(state.database, state.authorization, state.commands,
                          clock=lambda: state.now[0], wait_for_result=timeout)
    with pytest.raises(ResourceReadError) as pending:
        reads.read_action_preflight(scope, "committed-pending")
    assert pending.value.code == code and pending.value.pending is True
    assert state.commands.get(pending.value.command_ref)["status"] == "queued"
    rows = [row for row in audits(state, "committed-pending") if row["target_type"] == "resource_read"]
    assert {row["action"] for row in rows} == {"resource_read_queue", "resource_read_denied"}
    assert all(row["after"]["command_ref"] == pending.value.command_ref for row in rows)
