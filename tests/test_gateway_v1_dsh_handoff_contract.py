"""Real native Handoff HTTP, SQLite transactions and OpenAPI consumers."""

import copy
import json
import threading
from http.server import ThreadingHTTPServer

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from dsh_handoff_fixtures import HandoffNative, counts
from dsh_investigation_fixtures import Runtime, query_count
from test_gateway_dsh_messages import core as chat_core, message
from test_gateway_v1_dsh_chat_contract import setup_gateway, call, login, validate_response


def test_native_http_handoff_waiting_explicit_start_and_errors(tmp_path, monkeypatch):
    state = setup_gateway(tmp_path, monkeypatch)
    native = HandoffNative()
    chat, _, _, _ = chat_core(state, native)
    runtime = Runtime()
    investigations = DshInvestigations(
        state.database, state.reads, runtime, lambda: runtime.digest, authorization=state.authorization, process_epoch="http-handoff",
        model_status=lambda _: {"readiness": "ready", "configuration_revision": runtime.revision,
            "runtime": {"state": "ready", "active_model_revision": runtime.revision, "runtime_epoch": runtime.epoch}},
        clock=lambda: state.now[0],
    )
    monkeypatch.setattr(gateway_main, "_dsh_chat", lambda: chat)
    monkeypatch.setattr(gateway_main, "_dsh_investigations", lambda: investigations)
    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        alice, csrf = login(base, "alice")
        bob, bob_csrf = login(base, "bob")
        status, created, _ = call(base, "/api/v1/chat/sessions", cookie=alice, csrf=csrf,
                                  body={"engine": "dsh", "idempotency_key": "source"})
        assert status == 201
        chat_id = created["chat_session"]["id"]
        root = f"/api/v1/chat/sessions/{chat_id}"
        assert call(base, root + "/analysis/inputs", cookie=alice, csrf=csrf,
                    body=message(content="发布后异常"))[0] == 202
        status, page, _ = call(base, root + "/analysis/history", cookie=alice)
        assert status == 200
        validate_response("DshHistoryResponse", page)
        refs = [event["handoff"] for event in page["history"]["events"]]
        assert [ref["role"] for ref in refs] == ["user", "assistant"]
        body = {"native_selection": refs, "idempotency_key": "new-target", "target": {
            "type": "user_created_incident", "problem_summary": "发布后异常",
            "scope": {"cluster_id": "cluster-test", "deployment_target_id": state.target_id}}}
        before = counts(state)
        assert call(base, root + "/handoffs", body=body)[0] == 401
        assert call(base, root + "/handoffs", cookie=alice, body=body)[0] == 403
        assert call(base, root + "/handoffs", cookie=bob, csrf=bob_csrf, body=body)[0] == 404
        assert call(base, root + "/handoffs", cookie=alice, csrf=csrf,
                    body={**body, "native_selection": [{**refs[0], "text": "forged"} ]})[0] == 400
        assert call(base, root + "/handoffs", cookie=alice, csrf=csrf,
                    body={**body, "message_ids": ["forged"]})[0] == 400
        assert counts(state) == before
        status, accepted, _ = call(base, root + "/handoffs", cookie=alice, csrf=csrf, body=body)
        assert status == 201
        validate_response("ChatHandoffResponse", accepted)
        handoff = accepted["handoff"]
        assert handoff["selected_native_selection"] == refs and handoff["selected_message_ids"] == []
        assert handoff["execution_policy"] == "human_input_only"
        after = counts(state)
        assert after["diagnosis_requests"] == after["dsh_investigation_inputs"] == query_count(state) == 0
        assert len(native.inputs) == 1 and runtime.inputs == []
        native.fail_history = True
        status, replay, _ = call(base, root + "/handoffs", cookie=alice, csrf=csrf, body=body)
        assert status == 200 and replay["handoff"] == {**handoff, "idempotent": True}
        assert counts(state) == after
        native.fail_history = False
        existing = {"native_selection": refs[1:], "idempotency_key": "existing-target", "target": {
            "type": "existing_incident", "incident_id": handoff["incident_id"]}}
        status, appended, _ = call(base, root + "/handoffs", cookie=alice, csrf=csrf, body=existing)
        assert status == 201 and appended["handoff"]["investigation_id"] == handoff["investigation_id"]
        validate_response("ChatHandoffResponse", appended)
        after = counts(state)
        proof = native.events[-1].pop("handoff_proof")
        status, denied, _ = call(base, root + "/handoffs", cookie=alice, csrf=csrf,
                                  body={**existing, "idempotency_key": "not-completed"})
        assert status == 409 and denied["error"]["code"] == "handoff_source_not_completed"
        assert counts(state) == after
        native.events[-1]["handoff_proof"] = proof
        analysis_root = f"/api/v1/investigations/{handoff['investigation_id']}/analysis"
        status, waiting, _ = call(base, analysis_root, cookie=alice)
        assert status == 200
        validate_response("DshInvestigationAnalysisResponse", waiting)
        assert waiting["analysis"]["start_policy"] == "explicit"
        assert waiting["analysis"]["execution"] == "not_started" and waiting["analysis"]["latest_submission"] is None
        assert waiting["analysis"]["allowed_actions"] == ["confirm_query"]
        assert investigations.reconcile_due() == 0 and runtime.inputs == [] and query_count(state) == 0
        submission = {"action": "confirm_query", "content": "查询资源并分析已交接材料",
                      "idempotency_key": "explicit-start", "expected_cursor": None}
        status, receipt, _ = call(base, analysis_root + "/inputs", cookie=alice, csrf=csrf, body=submission)
        assert status == 202
        validate_response("DshInvestigationSubmissionResponse", receipt)
        assert call(base, analysis_root + "/inputs", cookie=alice, csrf=csrf, body=submission)[0] == 200
        assert len(runtime.inputs) == query_count(state) == 1
        assert "发布后异常" in runtime.inputs[0]["content"] and "待核实的回答" in runtime.inputs[0]["content"]
        assert "待核实的回答" not in json.dumps(runtime.inputs[0]["facts"])
        status, complete, _ = call(base, analysis_root, cookie=alice)
        assert status == 200 and complete["analysis"]["result_projected"]
        validate_response("DshInvestigationAnalysisResponse", complete)
        before = counts(state)
        terminal = copy.deepcopy(existing)
        terminal["idempotency_key"] = "terminal-target"
        status, denied, _ = call(base, root + "/handoffs", cookie=alice, csrf=csrf, body=terminal)
        assert status == 409 and denied["error"]["code"] == "investigation_terminal"
        assert counts(state) == before
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)
