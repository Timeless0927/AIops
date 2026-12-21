"""Real owner/authentication and OpenAPI through in-memory HTTP adapters."""
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

import jsonschema
from test_gateway_investigation_facts import facts_workflow as facts_workflow  # noqa: PLC0414 - pytest fixture export
from test_gateway_investigation_facts import gate_workflow as gate_workflow  # noqa: PLC0414 - pytest fixture export
from test_gateway_investigation_facts import wiring as wiring  # noqa: PLC0414 - pytest fixture export

from apps.aiops_k8s_gateway import main
from apps.aiops_k8s_gateway.investigation_facts_http import (
    InvestigationFactsHTTPAdapter,
)


def adapter(f):
    return InvestigationFactsHTTPAdapter(f.reader, lambda _: (f.viewer, "cookie"),
        lambda _: "facts-view", lambda code, message, request_id: {
            "request_id": request_id, "status": "failed", "service": "gateway",
            "error": {"code": code, "message": message}})


def request(f, *, query=None, investigation=None, method="GET", api=None):
    path = f"/api/v1/investigations/{investigation or f.investigation}/analysis/facts"
    query = query if query is not None else urlencode({"input_operation_id": f.input_id, "ids": ",".join(f.fact_ids)})
    responses = []
    handler = SimpleNamespace(command=method, path=path+"?"+query,
                              write_json=lambda status, value: responses.append((status, value)))
    handled = (api or adapter(f)).dispatch(handler, path)
    return handled, responses


def validate_http(status, value):
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    operation = spec["paths"]["/api/v1/investigations/{investigation_id}/analysis/facts"]["get"]
    schema = operation["responses"][str(status)]["content"]["application/json"]["schema"]
    jsonschema.Draft202012Validator(schema, resolver=jsonschema.RefResolver.from_schema(spec)).validate(value)


def test_http_serves_existing_shared_facts_dto_and_strict_query_contract(facts_workflow):
    f = facts_workflow
    handled, responses = request(f)
    assert handled and responses[0][0] == 200
    validate_http(*responses[0])
    assert [item["fact"] for item in responses[0][1]["facts"]] == f.tool_facts
    with f.state.database.connect() as conn:
        audit_start = conn.execute("SELECT max(id) FROM admin_audit").fetchone()[0]
    invalid = [
        "", "ids=x", "input_operation_id=x&ids", f"input_operation_id={f.input_id}&ids=x&ids=y",
        f"input_operation_id={f.input_id}&ids=x&target=foreign",
        f"input_operation_id={f.input_id}&ids=", f"input_operation_id={f.input_id}&ids=x,x",
        f"input_operation_id={f.input_id}&ids="+",".join(f"id-{n}" for n in range(21)),
        "input_operation_id=&ids=x", "input_operation_id="+"x"*201+"&ids=x",
        f"input_operation_id={f.input_id}&ids=%XX", f"input_operation_id={f.input_id}&ids=%FF",
        "input_operation_id=x&ids="+"x"*(64*1024),
    ]
    for query in invalid:
        handled, responses = request(f, query=query)
        assert handled and responses[0][0] == 400, query[:100]
        validate_http(*responses[0])
    for investigation in ("%2Fforeign", "%FF", "%XX", "x"*201):
        _, responses = request(f, investigation=investigation)
        assert responses[0][0] == 400
    with f.state.database.connect() as conn:
        audits = conn.execute("SELECT actor_id,target_id,action,result,request_id FROM admin_audit WHERE id>?",
                              (audit_start,)).fetchall()
    # Each authenticated denial commits once, including errors before Module.read.
    assert [tuple(row) for row in audits] == [(
        f.viewer.actor.actor_id, None, "resource_read_denied", "invalid_request", "facts-view",
    )] * (len(invalid) + 4)
    assert request(f, method="POST") == (False, [])


def test_http_parse_rejection_audit_failure_returns_500_without_facts(facts_workflow):
    f = facts_workflow
    with f.state.database.connect() as conn:
        audit_start = conn.execute("SELECT count(*) FROM admin_audit").fetchone()[0]
        conn.execute("CREATE TRIGGER reject_parse_audit BEFORE INSERT ON admin_audit BEGIN SELECT RAISE(ABORT,'unavailable'); END")
    invalid = [
        "", "input_operation_id=x&ids", "input_operation_id=x&ids=x&extra=x",
        "input_operation_id=x&ids=x&ids=y", "input_operation_id=x&input_operation_id=y&ids=x",
        "input_operation_id=x&ids=%XX", "input_operation_id=x&ids=%FF",
        "input_operation_id=x&ids=" + "x" * (64 * 1024),
    ]
    for investigation, query in [(None, value) for value in invalid] + [
            ("%XX", "input_operation_id=x&ids=x"), ("%FF", "input_operation_id=x&ids=x")]:
        handled, responses = request(f, investigation=investigation, query=query)
        assert handled and responses[0][0] == 500, (investigation, query[:80])
        validate_http(*responses[0])
        assert responses[0][1]["error"] == {
            "code": "facts_read_failed", "message": "Investigation facts could not be read"}
        assert "facts" not in responses[0][1]
        assert not any(fact_id in json.dumps(responses) for fact_id in f.fact_ids)
    with f.state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM admin_audit").fetchone()[0] == audit_start


def test_http_hides_foreign_input_and_requires_current_human_read_authority(facts_workflow):
    f = facts_workflow
    handled, responses = request(f, query="input_operation_id=other&ids=unknown")
    assert handled and responses[0][0] == 404
    validate_http(*responses[0])
    for who in ("bob", "admin"):
        f.viewer = f.state.session(who)
        _, responses = request(f)
        assert responses[0][0] == 404
        validate_http(*responses[0])
        assert f.input_id not in json.dumps(responses)
    f.viewer = None
    _, responses = request(f)
    assert responses[0][0] == 401
    validate_http(*responses[0])
    f.viewer = f.state.session()
    f.state.sessions.revoke(f.viewer.token)
    _, responses = request(f)
    assert responses[0][0] == 401


def test_http_response_budget_and_real_audit_failure_return_no_payload(facts_workflow, monkeypatch):
    f = facts_workflow
    with monkeypatch.context() as budget:
        budget.setattr("apps.aiops_k8s_gateway.investigation_facts.MAX_RESPONSE_BYTES", 1)
        _, responses = request(f)
        assert responses[0][0] == 413
        validate_http(*responses[0])
    with f.state.database.connect() as conn:
        conn.execute("CREATE TRIGGER reject_facts_audit BEFORE INSERT ON admin_audit BEGIN SELECT RAISE(ABORT,'unavailable'); END")
    _, responses = request(f)
    assert responses[0][0] == 500
    validate_http(*responses[0])
    assert not any(fact_id in json.dumps(responses) for fact_id in f.fact_ids)


def test_main_registers_working_facts_adapter_without_native_or_network(facts_workflow, monkeypatch):
    f = facts_workflow
    monkeypatch.setattr(main, "_DATABASE", f.state.database)
    monkeypatch.setattr(main, "_CONNECTOR_ENROLLMENTS", f.state.enrollments)
    monkeypatch.setattr(main, "_CONNECTOR_COMMANDS", f.state.commands)
    monkeypatch.setattr(main, "_gateway_sessions", lambda: f.state.sessions)
    monkeypatch.setattr(main, "_dsh_investigations", lambda: f.core)
    monkeypatch.setattr(main, "time", SimpleNamespace(time=lambda: f.state.now[0]))
    adapters = main._request_http_adapters()
    api = next(item for item in adapters if isinstance(item, InvestigationFactsHTTPAdapter))
    # Use the real session lookup/active-user HTTP boundary assembled by main.
    path = f"/api/v1/investigations/{f.investigation}/analysis/facts"
    responses = []
    handler = SimpleNamespace(command="GET", path=path+"?"+urlencode({
        "input_operation_id": f.input_id, "ids": ",".join(f.fact_ids)}),
        headers={"Authorization": "Bearer "+f.viewer.token},
        request_id=lambda: "facts-view",
        write_json=lambda status, value: responses.append((status, value)))
    assert api.dispatch(handler, urlsplit(handler.path).path)
    assert responses[0][0] == 200
    validate_http(*responses[0])
    assert [item["fact"] for item in responses[0][1]["facts"]] == f.tool_facts
    with f.state.database.connect() as conn:
        audit_start = conn.execute("SELECT count(*) FROM admin_audit").fetchone()[0]
        conn.execute("CREATE TRIGGER reject_anonymous_audit BEFORE INSERT ON admin_audit BEGIN SELECT RAISE(ABORT,'unavailable'); END")
    handler.headers.clear()
    for query in ("input_operation_id=x&ids=%FF", "input_operation_id=x&ids=x&extra=x",
                  "input_operation_id=x&ids=" + "x" * (64 * 1024)):
        responses.clear()
        handler.path = path + "?" + query
        assert api.dispatch(handler, path)
        assert responses[0][0] == 401
        validate_http(*responses[0])
        assert "facts" not in responses[0][1]
    with f.state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM admin_audit").fetchone()[0] == audit_start


def test_openapi_new_route_reuses_dto_and_bounds_all_inputs():
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    path = spec["paths"]["/api/v1/investigations/{investigation_id}/analysis/facts"]
    assert set(path) == {"get"}
    operation = path["get"]
    params = {p["name"]: p for p in operation["parameters"]}
    assert set(params) == {"investigation_id", "input_operation_id", "ids"}
    assert all(p["required"] for p in params.values())
    assert params["ids"]["schema"]["maxItems"] == 20
    assert params["ids"]["schema"]["uniqueItems"]
    assert set(operation["responses"]) == {"200", "400", "401", "404", "413", "500"}
