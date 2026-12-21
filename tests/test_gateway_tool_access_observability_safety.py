"""Three-stage authorization/gates and atomic delivery through public Interface."""
import json

import pytest

from apps.aiops_k8s_gateway.gateway_db import token_hash
from apps.aiops_k8s_gateway.tool_access import ToolAccessError
from test_gateway_tool_access_observability import observation_state, observation_calls, denial
from test_gateway_tool_registry import context
from tool_access_fixtures import rows, change, revoke_plugin, switch_profile


def legacy_manifest(f, manifest):
    """Inject retained/corrupt historical content, not a production mutation path.

    Restore the real frozen trigger in the same fixture Tx. invoke, authorization,
    auditing and all subsequent transactions are the production implementation.
    """
    with f.state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='tool_grants_frozen'").fetchone()[0]
        conn.execute("DROP TRIGGER tool_grants_frozen")
        conn.execute("UPDATE tool_grants SET tool_revisions_json=? WHERE handle_sha256=?",
                     (manifest, token_hash(f.grant["capability"])))
        conn.execute(sql)


def mutate(f, event):
    if event == "principal":
        change(f, "DELETE FROM sessions")
    elif event == "scope":
        change(f, "UPDATE resource_bindings SET revision=revision+1")
    elif event == "context":
        f.contexts.clear()
    elif event == "plugin":
        revoke_plugin(f)
    elif event == "profile":
        switch_profile(f)
    elif event == "epoch":
        f.health["runtime_epoch"] = "runtime-2"
    elif event == "registration":
        current = f.tools.get("query_metrics@1")
        f.state.sessions.mark_fresh(f.state.registry_session.token)
        f.tools.transition("query_metrics@1", state="disabled", expected_seq=current["seq"], **context(f.tools))
    elif event == "revision":
        current = f.mcp.get(f.integration["id"])
        f.mcp.update(current["id"], name="Changed", endpoint="https://other.invalid", credential=None,
            capabilities=f.capabilities, scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in f.scopes], enabled=True, expected_revision=current["revision"],
            actor_id="fixture-admin", reason="fixture drift", request_id="drift")
    elif event == "unavailable":
        change(f, "UPDATE mcp_integrations SET health_status='unavailable'")
    elif event == "verification":
        f.mcp.verify(f.integration["id"], actor_id="fixture-admin", reason="new observation", request_id="reverify",
            probe=lambda *_: {"status": "ok", "capabilities": [
                {**cap, "path": "/changed/" + cap["name"]} for cap in f.capabilities]})
    elif event == "ambiguous":
        f.add_integration()
    else:
        raise AssertionError(event)


def at_boundary(f, boundary, action):
    if boundary == "tx_a":
        action()
    elif boundary == "send_1":
        f.before_read = action
    elif boundary == "send_2":
        f.after_send = lambda count: action() if count == 1 else None
    else:
        f.after_read = lambda fact: action()


@pytest.mark.parametrize("boundary", ["tx_a", "send_1", "send_2", "tx_b"])
@pytest.mark.parametrize("event,code", [
    ("principal", "principal_revoked"), ("scope", "scope_changed"), ("context", "context_inactive"),
    ("plugin", "admission_revoked"), ("profile", "admission_revoked"), ("epoch", "stale_epoch"),
    ("registration", "tool_not_allowed"), ("revision", "integration_changed"),
    ("unavailable", "integration_unavailable"), ("verification", "integration_unavailable"),
    ("ambiguous", "integration_unavailable"),
])
def test_every_stage_revalidates_real_authority_and_frozen_binding(tmp_path, boundary, event, code):
    f = observation_state(tmp_path)
    at_boundary(f, boundary, lambda: mutate(f, event))
    error = denial(f, "result_withheld" if boundary == "tx_b" else code)
    assert len(f.sent) == {"tx_a": 0, "send_1": 0, "send_2": 1, "tx_b": 2}[boundary]
    call = observation_calls(f)[0]
    assert call["state"] == ("withheld" if boundary == "tx_b" else "failed")
    assert call["error_code"] == code
    grant = rows(f, "tool_grants")[-1]
    assert grant["calls_used"] == (0 if boundary == "tx_a" else 1)
    assert grant["result_bytes_used"] == 0 and len(rows(f, "tool_fact_payloads")) == 1
    transient = event in {"revision", "unavailable", "verification", "ambiguous"}
    assert grant["state"] == ("active" if transient else "revoked")
    assert rows(f, "tool_sessions")[0]["state"] == ("revoked" if event in {"scope", "context"} else "active")
    denied = [row for row in rows(f, "admin_audit") if row["action"] == "tool_call_denied"]
    assert denied[-1]["result"] == code


@pytest.mark.parametrize("key", ["get_service_topology", "get_service_topology@1"])
def test_writer_gate_before_issuance_registration_or_provider_lookup(tmp_path, key):
    f = observation_state(tmp_path)
    assert f.issue((key,)) is None
    assert not f.sent
    audit = [row for row in rows(f, "admin_audit") if row["action"] == "tool_grant_denied"][-1]
    assert audit["result"] == "tool_not_allowed"
    assert json.loads(audit["after_json"])["reason"] == "writer_not_ready"


@pytest.mark.parametrize("boundary", ["tx_a", "send_1", "send_2", "tx_b"])
@pytest.mark.parametrize("manifest,reason", [
    ('["query_metrics@1","get_service_topology@1"]', "writer_not_ready"),
    ('["query_metrics@1","get_service_topology"]', "writer_not_ready"),
    ('["query_metrics@1","query_logs"]', None),
    ('["query_metrics@1","query_metrics@1"]', None),
    ('["query_metrics@1",null]', None), ('{', None),
])
def test_whole_legacy_manifest_fails_closed_at_first_encounter(tmp_path, boundary, manifest, reason):
    f = observation_state(tmp_path)
    at_boundary(f, boundary, lambda: legacy_manifest(f, manifest))
    denial(f, "result_withheld" if boundary == "tx_b" else "tool_not_allowed")
    assert len(f.sent) == {"tx_a": 0, "send_1": 0, "send_2": 1, "tx_b": 2}[boundary]
    grant = rows(f, "tool_grants")[-1]
    assert grant["state"] == "revoked" and grant["revoke_reason"] == "admission_revoked"
    assert grant["calls_used"] == (0 if boundary == "tx_a" else 1)
    assert grant["result_bytes_used"] == 0
    denied = [row for row in rows(f, "admin_audit") if row["action"] == "tool_call_denied"][-1]
    assert denied["result"] == "tool_not_allowed"
    if reason:
        assert json.loads(denied["after_json"])["reason"] == reason
    assert len(rows(f, "tool_fact_payloads")) == 1


def test_topology_call_gated_even_without_registration_and_does_not_charge(tmp_path):
    f = observation_state(tmp_path)
    denial(f, "tool_not_allowed", f.call("get_service_topology"))
    assert not f.sent and not observation_calls(f)
    assert rows(f, "tool_grants")[-1]["calls_used"] == 0
    audit = [row for row in rows(f, "admin_audit") if row["action"] == "tool_call_denied"][-1]
    assert json.loads(audit["after_json"])["reason"] == "writer_not_ready"


@pytest.mark.parametrize("action,stage,sends", [
    ("tool_call_admit", "tx_a", 0), ("tool_call_denied", "send_1", 0),
    ("mcp_integration_invoke_authorized", None, 0), ("tool_call_fetched", None, 2),
])
def test_audit_failure_never_sends_or_accepts_without_durable_evidence(tmp_path, action, stage, sends):
    f = observation_state(tmp_path)
    change(f, f"CREATE TRIGGER fixture_audit_failure BEFORE INSERT ON admin_audit WHEN NEW.action='{action}' "
              "BEGIN SELECT RAISE(ABORT,'controlled audit failure'); END")
    if stage == "send_1":
        f.before_read = lambda: f.contexts.clear()
    denial(f, "audit_unavailable")
    assert len(f.sent) == sends
    assert len(rows(f, "tool_fact_payloads")) == 1
    assert rows(f, "tool_grants")[-1]["result_bytes_used"] == 0
    assert not any(row["state"] == "fetched" for row in observation_calls(f))
    if stage == "send_1":
        assert rows(f, "tool_sessions")[0]["state"] == "active"  # denial/revoke Tx rolled back


@pytest.mark.parametrize("table,operation,condition", [
    ("tool_fact_payloads", "INSERT", "1"),
    ("tool_calls", "UPDATE", "NEW.state='fetched'"),
    ("tool_grants", "UPDATE", "NEW.result_bytes_used>OLD.result_bytes_used"),
])
def test_payload_fetched_and_bytes_rollback_together(tmp_path, table, operation, condition):
    f = observation_state(tmp_path)
    anchors = rows(f, "tool_session_anchors")
    change(f, f"CREATE TRIGGER fixture_rollback BEFORE {operation} ON {table} WHEN {condition} "
              "BEGIN SELECT RAISE(ABORT,'controlled rollback'); END")
    denial(f, "audit_unavailable")
    assert len(f.sent) == 2
    assert len(rows(f, "tool_fact_payloads")) == 1
    assert observation_calls(f)[0]["state"] == "admitted"
    assert rows(f, "tool_grants")[-1]["result_bytes_used"] == 0
    assert rows(f, "tool_session_anchors") == anchors
    assert not any(row["action"] == "tool_call_fetched" and row["target_id"] == observation_calls(f)[0]["id"]
                   for row in rows(f, "admin_audit"))


@pytest.mark.parametrize("arguments", [{"metric": "cpu"}, {"metric": "pod_ready", "window": "99h"},
                                       {"metric": "pod_ready", "end": "bad"}])
def test_full_observation_input_contract_rejects_before_admission_count(tmp_path, arguments):
    f = observation_state(tmp_path)
    denial(f, "invalid_request", f.call(arguments=arguments))
    assert not f.sent and rows(f, "tool_grants")[-1]["calls_used"] == 0


def test_tx_b_rechecks_source_after_preparation_and_withholds_without_bytes(tmp_path):
    f = observation_state(tmp_path)
    prepared = {}
    f.after_read = lambda fact: prepared.update(fact=fact)
    def between_preparation_and_delivery(number):
        if number == 4:
            mutate(f,'revision')
    f.before_stage = between_preparation_and_delivery
    denial(f, "result_withheld")
    assert len(f.sent) == 2
    assert observation_calls(f)[0]["state"] == "withheld"
    assert observation_calls(f)[0]["error_code"] == "integration_changed"
    assert rows(f, "tool_grants")[-1]["result_bytes_used"] == 0
    assert len(rows(f, "tool_fact_payloads")) == 1
