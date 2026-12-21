"""G1-8 public HTTP errors, real signed submit and unchanged business state."""

import threading
from http.server import ThreadingHTTPServer

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway.chat_handoffs import ChatHandoffs
from apps.aiops_k8s_gateway.dsh_chat import DshChat
from apps.aiops_k8s_gateway.dsh_chat_http import DshChatHTTPAdapter
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from dsh_handoff_fixtures import HandoffNative, new_target
from dsh_investigation_fixtures import Runtime as InvestigationRuntime
from dsh_resource_target_fixtures import register_target, runtime_client, business_rows
from test_gateway_dsh_messages import core as message_core, message
from test_gateway_v1_dsh_chat_contract import setup_gateway, call, login, validate_response


def test_resource_target_http_start_query_handoff_and_investigation_boundaries(tmp_path, monkeypatch):
    state = setup_gateway(tmp_path, monkeypatch)
    target = register_target(state)
    native = HandoffNative()
    client, opener = runtime_client(native)
    chat, chats, _, _ = message_core(state, native)
    # Use the real transport client for every Chat call, including submit validation.
    chat = DshChat(state.database, chats, state.reads, client, lambda: client.digest,
        authorization=state.authorization, process_epoch="http-resource-target", clock=lambda: state.now[0],
        model_status=lambda _: {"readiness": "ready", "configuration_revision": client.revision,
            "runtime": {"state": "ready", "active_model_revision": client.revision, "runtime_epoch": client.epoch}})
    runtime = InvestigationRuntime()
    investigations = DshInvestigations(state.database, state.reads, runtime, lambda: runtime.digest,
        authorization=state.authorization, process_epoch="http-investigation", clock=lambda: state.now[0],
        model_status=lambda _: {"readiness": "ready", "configuration_revision": runtime.revision,
            "runtime": {"state": "ready", "active_model_revision": runtime.revision, "runtime_epoch": runtime.epoch}})

    def adapter():
        identity = gateway_main._identity_http()
        return DshChatHTTPAdapter(chat, identity.request_session, identity.csrf_valid,
                                 gateway_main._request_id, gateway_main._error_payload)

    monkeypatch.setattr(gateway_main, "_dsh_chat", lambda: chat)
    monkeypatch.setattr(gateway_main, "_dsh_chat_http", adapter)
    monkeypatch.setattr(gateway_main, "_dsh_investigations", lambda: investigations)
    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        alice, csrf = login(base, "alice")
        bob, bob_csrf = login(base, "bob")
        _, created, _ = call(base, "/api/v1/chat/sessions", cookie=alice, csrf=csrf,
            body={"engine": "dsh", "idempotency_key": "device-chat"})
        root = f"/api/v1/chat/sessions/{created['chat_session']['id']}"
        payload = {"action": "start", "deployment_target_id": target["target_id"],
                   "content": "设备只读问答", "idempotency_key": "device-start"}
        before = business_rows(state)
        assert call(base, root + "/analysis/inputs", body=payload)[0] == 401
        assert call(base, root + "/analysis/inputs", cookie=alice, body=payload)[0] == 403
        assert call(base, root + "/analysis/inputs", cookie=bob, csrf=bob_csrf, body=payload)[0] == 404
        status, error, _ = call(base, root + "/analysis/inputs", cookie=alice, csrf=csrf,
            body={**payload, "query_type": "k8s.deployment_status.v1"})
        assert status == 400 and error["error"]["code"] == "invalid_request"
        validate_response("DshErrorResponse", error)
        assert business_rows(state) == before and opener.calls == []
        status, accepted, _ = call(base, root + "/analysis/inputs", cookie=alice, csrf=csrf, body=payload)
        assert status == 202
        validate_response("DshSubmissionResponse", accepted)
        assert call(base, root + "/analysis/inputs", cookie=alice, csrf=csrf, body=payload)[0] == 200
        status, analysis, _ = call(base, root + "/analysis", cookie=alice)
        assert status == 200 and "target" not in analysis["analysis"]
        assert analysis["analysis"]["resource_target"]["target_id"] == target["target_id"]
        validate_response("DshAnalysisResponse", analysis)
        _, history, _ = call(base, root + "/analysis/history", cookie=alice)
        refs = [event["handoff"] for event in history["history"]["events"]]
        before = business_rows(state)
        calls = len(opener.calls)
        confirm = {"action": "confirm_query", "query_type": "k8s.deployment_status.v1",
                   "content": "重新查询", "idempotency_key": "query", "expected_cursor": analysis["analysis"]["cursor"]}
        status, error, _ = call(base, root + "/analysis/inputs", cookie=alice, csrf=csrf, body=confirm)
        assert status == 400 and error["error"]["code"] == "invalid_request" and "submission" not in error
        target_body = {"type": "user_created_incident", "problem_summary": "设备异常",
                       "scope": {"deployment_target_id": state.target_id}}
        status, error, _ = call(base, root + "/handoffs", cookie=alice, csrf=csrf,
            body={"native_selection": refs, "idempotency_key": "source-unsupported", "target": target_body})
        assert status == 400 and error["error"]["code"] == "resource_type_unsupported"
        assert business_rows(state) == before and len(opener.calls) == calls

        # An unscoped Chat cannot create a non-K8s User Incident through scope freezing.
        unscoped = chats.create(state.users["alice"], engine="dsh", idempotency_key="unscoped")["id"]
        session = state.session()
        receipt, _ = chat.submit_input(session, unscoped, message(), request_id="unscoped")
        source = [{"input_id": receipt["input_id"], "seq": native.events[-1]["seq"], "role": "assistant"}]
        path = f"/api/v1/chat/sessions/{unscoped}/handoffs"
        before = business_rows(state)
        status, error, _ = call(base, path, cookie=alice, csrf=csrf, body={"native_selection": source,
            "idempotency_key": "target-unsupported", "target": {**target_body,
                "scope": {"deployment_target_id": target["target_id"]}}})
        assert status == 400 and error["error"]["code"] == "resource_type_unsupported"
        assert business_rows(state) == before

        # Corrupt/pre-existing associations must also fail before reserving an Investigation input.
        handoff = ChatHandoffs(state.database, clock=lambda: state.now[0], native_chat=chat).execute_native(
            session=session, session_id=unscoped, native_selection=source, idempotency_key="k8s-target",
            request_id="k8s-handoff", **new_target(state))
        with state.database.connect() as conn:
            conn.execute("UPDATE incidents SET deployment_target_id=? WHERE id=?", (target["target_id"], handoff["incident_id"]))
        before = business_rows(state)
        path = f"/api/v1/investigations/{handoff['investigation_id']}/analysis/inputs"
        body = {"action": "confirm_query", "content": "调查设备", "idempotency_key": "unsupported", "expected_cursor": None}
        assert call(base, path, body=body)[0] == 401
        assert call(base, path, cookie=alice, body=body)[0] == 403
        assert call(base, path, cookie=bob, csrf=bob_csrf, body=body)[0] == 404
        status, error, _ = call(base, path, cookie=alice, csrf=csrf, body=body)
        assert status == 400 and error["error"]["code"] == "resource_type_unsupported" and "submission" not in error
        validate_response("DshInvestigationErrorResponse", error)
        assert business_rows(state) == before and runtime.inputs == []
        assert all(value["facts"] == [] for _, value in native.inputs)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_non_k8s_http_rejection_preserves_expired_candidate_and_business_rows(tmp_path, monkeypatch):
    from aiops.contracts.dsh import canonical_json
    from dsh_resource_target_fixtures import expired_candidate, trace_business_writes
    from test_gateway_dsh_chat import start

    state = setup_gateway(tmp_path, monkeypatch)
    target = register_target(state)
    native = HandoffNative()
    chat, chats, _, _ = message_core(state, native)
    monkeypatch.setattr(gateway_main, "_dsh_chat", lambda: chat)
    session = state.session()
    source = chats.create(session.actor.actor_id, engine="dsh", idempotency_key="unscoped")["id"]
    receipt, _ = chat.submit_input(session, source, message(), request_id="seed-source")
    refs = [{"input_id": receipt["input_id"], "seq": native.events[-1]["seq"], "role": "assistant"}]
    generic_source = chats.create(session.actor.actor_id, engine="dsh", idempotency_key="generic")["id"]
    payload = start(target["target_id"])
    payload.pop("query_type")
    receipt, _ = chat.submit_input(session, generic_source, payload, request_id="seed-generic")
    generic_refs = [{"input_id": receipt["input_id"], "seq": native.events[-1]["seq"], "role": "assistant"}]
    handoffs = ChatHandoffs(state.database, clock=lambda: state.now[0], native_chat=chat)
    accepted = handoffs.execute_native(session=session, session_id=source, native_selection=refs,
        idempotency_key="seed-handoff", request_id="seed", **new_target(state))
    user_target = {"type": "user_created_incident", "problem_summary": "发布后服务异常",
                   "scope": new_target(state)["frozen_scope"]["selection"]}
    generic_target = {**user_target, "scope": {"deployment_target_id": target["target_id"]}}
    associated = {**user_target, "scope": {"incident_id": accepted["incident_id"]}}
    existing = {"type": "existing_incident", "incident_id": accepted["incident_id"]}
    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        alice, csrf = login(base, "alice")
        cleanup = []
        with monkeypatch.context() as traced:
            writes = trace_business_writes(state, traced, session_cleanup=cleanup)
            cases = [("source", generic_source, generic_refs, user_target, "source"),
                     ("user_target", source, refs, generic_target, "target"),
                     ("padded_user_target", source, refs, {**generic_target, "scope": {"deployment_target_id": f" {target['target_id']} "}}, "padded-target"),
                     ("associated", source, refs, associated, "associated"),
                     ("existing", source, refs, existing, "existing"),
                     ("padded_existing", source, refs, {**existing, "incident_id": f" {accepted['incident_id']} "}, "padded-existing"),
                     ("replay", source, refs, user_target, "seed-handoff"),
                     ("padded_replay", source, refs, user_target, " seed-handoff ")]
            for name, chat_id, selection, destination, key in cases:
                with state.database.connect() as conn:
                    snapshot = {"deployment_target_id": target["target_id"]}
                    conn.execute("UPDATE dsh_investigations SET target_snapshot_json=? WHERE investigation_id=?",
                        (canonical_json(snapshot).decode(), accepted["investigation_id"]))
                    assert conn.execute("SELECT deployment_target_id FROM incidents WHERE id=?",
                        (accepted["incident_id"],)).fetchone()[0] == state.target_id
                expired_candidate(state)
                before = business_rows(state)
                writes.clear()
                status, error, _ = call(base, f"/api/v1/chat/sessions/{chat_id}/handoffs", cookie=alice, csrf=csrf,
                    body={"native_selection": selection, "idempotency_key": key, "target": destination})
                assert writes == [] and business_rows(state) == before, (name, writes)
                assert status == 400 and error["error"]["code"] == "resource_type_unsupported", (name, status, error)
        # Authentication's expired-Session DELETE is recorded separately, never silently ignored.
        assert cleanup and all("DELETE FROM sessions WHERE expires_at <=" in sql for sql in cleanup)
        # K8s User Incident creation still performs the existing candidate cleanup.
        with state.database.connect() as conn:
            conn.execute("UPDATE dsh_investigations SET target_snapshot_json=? WHERE investigation_id=?",
                (canonical_json(state.catalog.read_target_in(conn, state.target_id)).decode(), accepted["investigation_id"]))
        expired_candidate(state)
        status, result, _ = call(base, f"/api/v1/chat/sessions/{source}/handoffs", cookie=alice, csrf=csrf,
            body={"native_selection": refs, "idempotency_key": "k8s-cleanup", "target": user_target})
        assert status == 201 and result["handoff"]["target_type"] == "user_created_incident"
        with state.database.connect() as conn:
            assert tuple(conn.execute("SELECT rotation_state,candidate_credential_hash,candidate_expires_at "
                                      "FROM connector_enrollments").fetchone()) == ("current", None, None)
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)
