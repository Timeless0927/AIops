"""Exact-input display through real accepted facts, authorization and SQLite."""
import json
import socket

import pytest
from test_gateway_investigation_action_gate import gate_workflow as gate_workflow  # noqa: PLC0414 - pytest fixture export
from test_gateway_investigation_action_gate import published_gate
from test_gateway_investigation_action_gate import wiring as wiring  # noqa: PLC0414 - pytest fixture export

from aiops.contracts.dsh import validate
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.investigation_facts import (
    InvestigationFacts,
    InvestigationFactsError,
)


def started(f, *, user=False):
    f.start(user=user)
    published_gate(f)
    f.viewer = f.state.session()
    f.input_id = f.runtime.inputs[-1]["operation_id"]
    f.fact_ids = [fact["fact_id"] for fact in f.tool_facts]
    f.reader = InvestigationFacts(f.state.database, authorization=f.state.authorization, clock=lambda: f.state.now[0])
    return f


@pytest.fixture
def facts_workflow(gate_workflow):
    return started(gate_workflow)


def read(f, **changes):
    values = {"input_operation_id": f.input_id, "fact_ids": f.fact_ids, "request_id": "facts-view"}
    values.update(changes)
    return f.reader.read(f.viewer, f.investigation, **values)


def business(f):
    with f.state.database.connect() as conn:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                  if row[0] not in {"admin_audit", "sqlite_sequence"}]
        return {table: [tuple(row) for row in conn.execute('SELECT * FROM "'+table+'"')] for table in tables}


def deny(f, code="not_found", **changes):
    with pytest.raises(InvestigationFactsError) as exc:
        read(f, **changes)
    assert exc.value.code == code


def test_published_mixed_facts_keep_original_payload_display_and_only_write_viewer_audit(facts_workflow, monkeypatch):
    f = facts_workflow
    def forbidden(*args, **kwargs):
        raise AssertionError("Display cannot invoke acquisition, native or network")
    monkeypatch.setattr(DshInvestigations, "check_tool_context_in", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    before = business(f)
    reads = len(f.sent), len(f.source.sent), len(f.runtime.inputs)
    for _ in range(2):
        response = validate("DshFactsResponse", read(f))
        assert [item["fact"] for item in response["facts"]] == f.tool_facts
        assert [item["tool_revision"] for item in response["facts"]] == [
            "k8s_deployment_status@1", "query_metrics@1", "query_logs@1"]
        assert all("tool_revision" not in item["fact"] for item in response["facts"][1:])
        assert response["fact_context"] == {"input_operation_id": f.input_id, "references": [
            {"fact_id": fact["fact_id"], "origin_input_id": f.input_id,
                 "observed_at": fact["observed_at"], "relation": "same_input"} for fact in f.tool_facts]}
        assert all(item["display"]["title"] for item in response["facts"])
    assert business(f) == before
    assert (len(f.sent), len(f.source.sent), len(f.runtime.inputs)) == reads
    with f.state.database.connect() as conn:
        audits = conn.execute("SELECT actor_id,result,after_json FROM admin_audit WHERE action='investigation_facts_read'").fetchall()
    assert len(audits) == 2 and all(tuple(row[:2]) == (f.viewer.actor.actor_id, "succeeded") for row in audits)
    assert not any(fact_id in json.dumps([tuple(row) for row in audits]) for fact_id in f.fact_ids)


@pytest.mark.parametrize("change", ["foreign_viewer", "admin", "membership", "role", "binding", "environment", "source", "input", "cycle"])
def test_original_input_and_current_viewer_both_authorize_exact_resource(facts_workflow, change):
    f = facts_workflow
    if change in {"foreign_viewer", "admin"}:
        f.viewer = f.state.session("bob" if change == "foreign_viewer" else "admin")
    elif change == "source":
        f.incidents.test_sources.revoke("test-source", expected_revision=1, session=f.state.session("admin"),
            reason="withdraw", request_id="withdraw")
    elif change == "input":
        deny(f, input_operation_id="another-input")
        return
    elif change == "cycle":
        from test_gateway_investigation_candidate_feed import deliver
        deliver(f.incidents, fingerprint="signal-1", alertname="DeploymentUnavailable", status="resolved")
        f.state.now[0] += 300
        assert f.incidents.workbench(f.incident, team_ids=None, actor_capabilities=[])["incident"]["status"] == "resolved"
        deliver(f.incidents, fingerprint="signal-1", alertname="DeploymentUnavailable",
                occurrence="2026-10-26T00:10:00Z")
    else:
        with f.state.database.connect() as conn:
            sql = {
                "membership": "UPDATE team_memberships SET active=0",
                "role": "UPDATE role_bindings SET active=0 WHERE role='sre'",
                "binding": "UPDATE resource_bindings SET revision=revision+1",
                "environment": "UPDATE clusters SET environment='test'",
            }[change]
            conn.execute(sql)
    before = business(f)
    deny(f)
    assert business(f) == before


@pytest.mark.parametrize("cause", ["session", "user"])
def test_current_viewer_authentication_failure_is_unauthorized(facts_workflow, cause):
    f = facts_workflow
    if cause == "session":
        f.state.sessions.revoke(f.viewer.token)
    else:
        with f.state.database.connect() as conn:
            conn.execute("UPDATE users SET disabled=1 WHERE id=?", (f.viewer.actor.actor_id,))
    deny(f, "unauthorized")


def test_new_login_cannot_renew_original_user_input(gate_workflow):
    f = started(gate_workflow, user=True)
    assert len(read(f)["facts"]) == 3
    f.state.sessions.revoke(f.original_session.token)
    f.viewer = f.state.session()
    deny(f)


def test_viewer_expiring_during_read_receives_no_facts(facts_workflow):
    f = facts_workflow
    f.reader.clock = iter([f.state.now[0], f.viewer.expires_at + 1]).__next__
    deny(f, "unauthorized")
    with f.state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE action='investigation_facts_read'").fetchone()[0] == 0


def test_unknown_prefetch_and_preflight_are_not_tool_facts(facts_workflow):
    f = facts_workflow
    prefetch = f.runtime.inputs[-1]["facts"][0]["fact_id"]
    with f.state.database.connect() as conn:
        preflight = json.loads(conn.execute("SELECT fact_json FROM investigation_action_preflights").fetchone()[0])["fact_id"]
    response = read(f, fact_ids=["foreign-or-unknown", prefetch, preflight])
    assert response["facts"] == [] and response["fact_context"]["references"] == []


def test_other_input_facts_are_not_returned_and_never_relabelled(facts_workflow):
    f = facts_workflow
    current = f.core.analysis(f.viewer, f.investigation, request_id="cursor")
    f.core.submit_input(f.viewer, f.investigation,
        {"action": "continue", "content": "explain", "idempotency_key": "next-input", "expected_cursor": current["cursor"]},
        request_id="next-input")
    next_id = f.runtime.inputs[-1]["operation_id"]
    assert next_id != f.input_id
    response = read(f, input_operation_id=next_id)
    assert response["facts"] == []
    assert response["fact_context"] == {"input_operation_id": next_id, "references": []}


@pytest.mark.parametrize("failure", ["success_audit", "all_audits"])
def test_audit_failure_never_delivers_facts(facts_workflow, failure):
    f = facts_workflow
    with f.state.database.connect() as conn:
        condition = "WHEN NEW.action='investigation_facts_read'" if failure == "success_audit" else ""
        conn.execute(f"CREATE TRIGGER reject_facts_audit BEFORE INSERT ON admin_audit {condition} BEGIN SELECT RAISE(ABORT,'audit unavailable'); END")
    before = business(f)
    deny(f, "facts_read_failed")
    assert business(f) == before
    with f.state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE action='investigation_facts_read'").fetchone()[0] == 0


def test_exact_wire_budget_rejects_whole_response_without_success_audit(facts_workflow, monkeypatch):
    f = facts_workflow
    response = read(f)
    size = len(json.dumps(response, sort_keys=True, separators=(",", ":")).encode())
    monkeypatch.setattr("apps.aiops_k8s_gateway.investigation_facts.MAX_RESPONSE_BYTES", size)
    assert read(f) == response
    monkeypatch.setattr("apps.aiops_k8s_gateway.investigation_facts.MAX_RESPONSE_BYTES", size - 1)
    deny(f, "response_too_large")


@pytest.mark.parametrize("ids", [[], ["x"] * 2, ["x"] * 21, [""], ["x" * 201]])
def test_module_enforces_bounded_unique_identifiers(facts_workflow, ids):
    deny(facts_workflow, "invalid_request", fact_ids=ids)
