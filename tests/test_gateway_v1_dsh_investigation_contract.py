"""HTTP adapter integration: actual Gateway login, ingress, CSRF and V1 consumers."""

import json
import threading
from chat_history_fixtures import seed_legacy_branch_history, seed_legacy_session
from http.server import ThreadingHTTPServer

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.incident import AlertSignal, IncidentService
from dsh_investigation_fixtures import Runtime, query_count
from test_gateway_v1_dsh_chat_contract import setup_gateway, call, login, validate_response


def test_authenticated_alert_native_result_and_explicit_input_contract(tmp_path, monkeypatch):
    import hashlib
    from datetime import UTC, datetime

    from dsh_investigation_fixtures import configure_source

    from aiops.contracts.alert_sources import (
        digest,
        normalize_payload,
        normalized_digest,
    )
    from apps.aiops_k8s_gateway.alert_source_http import AlertSourceHTTPAdapter
    from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
    from apps.aiops_k8s_gateway.investigation_evidence import InvestigationEvidenceSink
    from apps.aiops_k8s_gateway.investigation_routing import persist_alert_request_in
    from apps.aiops_k8s_gateway.resource_reads import ResourceReads

    state = setup_gateway(tmp_path, monkeypatch)
    sources = configure_source(state, tmp_path)
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database),
        alert_sources=sources, persist_alert_request_in=persist_alert_request_in, clock=lambda: state.now[0])
    audit = GatewayAudit(state.database, clock=lambda: state.now[0])
    state.reads = ResourceReads(state.database, state.authorization, state.commands, clock=lambda: state.now[0],
        wait_for_result=state.finish_read, acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    runtime = Runtime()
    core = DshInvestigations(state.database, state.reads, runtime, lambda: runtime.digest, authorization=state.authorization,
        process_epoch="http-gateway", automatic_investigation_enabled=True,
        model_status=lambda _: {"readiness": "ready", "configuration_revision": runtime.revision,
            "runtime": {"state": "ready", "active_model_revision": runtime.revision, "runtime_epoch": runtime.epoch}},
        clock=lambda: state.now[0])
    source_http = AlertSourceHTTPAdapter(sources, incidents, gateway_main._identity_http(), audit)
    monkeypatch.setattr(gateway_main, "_alert_source_http", lambda: source_http)
    monkeypatch.setattr(gateway_main, "_incident_service", lambda: incidents)
    monkeypatch.setattr(gateway_main, "_dsh_investigations", lambda: core)
    monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "http-ingress-secret")
    with state.database.connect() as conn:
        target = state.catalog.read_target_in(conn, state.target_id)
        resource = state.authorization.resource_target_in(conn, state.target_id)
    fingerprint = hashlib.sha256(json.dumps(target, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()

    def rows():
        with state.database.connect() as conn:
            tables = [row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            business = {table: sorted((dict(row) for row in conn.execute(f'SELECT * FROM "{table}"')), key=repr)
                        for table in tables if table != "admin_audit"}
            return business, [dict(row) for row in conn.execute("SELECT * FROM admin_audit ORDER BY id")]

    def authorization(actor="alice", *, denied=False):
        return {"actor_id": state.users[actor], "target_type": "resource_read", "target_id": state.target_id,
            "action": "resource_read_denied" if denied else "resource_read_authorize", "reason": "k8s.deployment_status.v1",
            "after": {"query_type": "k8s.deployment_status.v1", "command_ref": None} if denied else {
                "authorizing_binding_ids": [state.role_id], "binding_fingerprint": fingerprint,
                "query_type": "k8s.deployment_status.v1", "command_ref": None},
            "result": "not_found" if denied else "authorized"}

    def unexpected_io(*_args, **_kwargs):
        raise AssertionError("Read-only/rejected/replayed HTTP must not call Runtime, model or Connector")

    request_number = 0

    def http(path, *, expected_audit=(), unchanged=False, **kwargs):
        nonlocal request_number
        request_number += 1
        request_id = f"source-http-{request_number}"
        before_business, before_audit = rows()
        kwargs["headers"] = {**kwargs.get("headers", {}), "X-Request-ID": request_id}
        with monkeypatch.context() as guarded:
            if unchanged:
                for method in ("health", "view", "submit"):
                    guarded.setattr(runtime, method, unexpected_io)
                guarded.setattr(core, "model_status", unexpected_io)
                guarded.setattr(core, "admit_profile", unexpected_io)
                guarded.setattr(state.reads, "read_deployment_status", unexpected_io)
                guarded.setattr(state.reads, "read_action_preflight", unexpected_io)
            response = call(base, path, **kwargs)
        after_business, after_audit = rows()
        if unchanged:
            assert after_business == before_business
        specs = expected_audit(response, request_id) if callable(expected_audit) else expected_audit
        expected = []
        for index, spec in enumerate(specs, 1):
            expected.append({
                "id": before_audit[-1]["id"] + index if before_audit else index,
                "actor_id": spec["actor_id"], "target_type": spec["target_type"], "target_id": spec["target_id"],
                "action": spec["action"], "reason": spec["reason"], "before_json": None,
                "after_json": json.dumps(spec["after"], ensure_ascii=False, sort_keys=True) if spec["after"] else None,
                "result": spec["result"], "request_id": request_id, "created_at": state.now[0]})
        assert after_audit == before_audit + expected
        if path == "/webhooks/alertmanager":
            assert response[1] == {"ok": False, "message": "alertmanager bearer token verification failed"}
        else:
            assert response[1]["request_id"] == request_id
        return response

    def sign_in(username):
        status, _, cookie = http("/auth/login",
            body={"username": username, "password": f"{username}-test-password", "session_mode": "cookie"})
        assert status == 200 and cookie
        cookie = cookie.split(";", 1)[0]
        status, value, _ = http("/auth/csrf", cookie=cookie, unchanged=True)
        assert status == 200
        return cookie, value["csrf_token"]

    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    try:
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        alice, csrf = sign_in("alice")
        bob, _ = sign_in("bob")
        admin, admin_csrf = sign_in("admin")
        alert = {"alerts": [{"fingerprint": "http-alert", "status": "firing", "startsAt": "2026-10-26T00:00:00Z",
            "labels": {"alertname": "DeploymentUnavailable", "cluster": "cluster-test",
                       "namespace": "shop", "deployment": "checkout"}}]}
        assert http("/webhooks/alertmanager", body=alert, unchanged=True)[0] == 401

        def ingress_audit(response, _request_id):
            receipt = response[1]["receipts"][0]
            return [{"actor_id": None, "target_type": "alert_source", "target_id": "test-source",
                "action": "alert_source_receive", "reason": "accepted", "after": {
                    "event_id": receipt["event_id"], "proof_ref": receipt["proof_ref"],
                    "auth_revision": sources.get("test-source")["auth_revision"]}, "result": "success"}]

        status, ingested, _ = http("/webhooks/alertmanager/test-source", body=alert,
            headers={"Authorization": "Bearer fake-dsh-investigation-only-secret"}, expected_audit=ingress_audit)
        assert status == 200 and ingested["ok"] and len(ingested["receipts"]) == 1
        received = ingested["receipts"][0]
        incident_id = received["incident_id"]
        status, workbench, _ = http(f"/api/v1/incidents/{incident_id}/workbench", cookie=alice, unchanged=True)
        assert status == 200
        investigation_id = workbench["investigation"]["id"]
        with state.database.connect() as conn:
            link = dict(conn.execute("SELECT * FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone())
            principal = dict(conn.execute("SELECT * FROM investigation_principals WHERE investigation_id=?", (investigation_id,)).fetchone())
            proof = dict(conn.execute("SELECT * FROM alert_source_proofs WHERE proof_ref=?", (received["proof_ref"],)).fetchone())
            event = dict(conn.execute("SELECT * FROM alert_source_events WHERE event_id=?", (received["event_id"],)).fetchone())
            assert conn.execute("SELECT cycle_id FROM incidents WHERE id=?", (incident_id,)).fetchone()[0] == 1
            assert conn.execute("SELECT cycle_id FROM investigations WHERE id=?", (investigation_id,)).fetchone()[0] == 1
        raw = json.dumps(alert).encode()
        signal = normalize_payload(raw)[0]
        revision = sources.get("test-source")["auth_revision"]
        assert received == {"event_id": digest({"source_id": "test-source", "signal": signal.document()}),
            "source_id": "test-source", "auth_revision": revision, "proof_ref": proof["proof_ref"],
            "request_id": ingested["request_id"], "disposition": "accepted", "incident_id": incident_id}
        assert proof == {"proof_ref": received["proof_ref"], "source_id": "test-source", "auth_revision": revision,
            "request_id": ingested["request_id"], "body_digest": hashlib.sha256(raw).hexdigest(),
            "normalized_digest": normalized_digest((signal,)), "verified_at": state.now[0]}
        assert event == {"event_id": received["event_id"], "source_id": "test-source", "auth_revision": revision,
            "proof_ref": proof["proof_ref"], "request_id": proof["request_id"],
            "receipt_json": json.dumps(received, sort_keys=True, ensure_ascii=False, separators=(",", ":"))}
        assert principal == {"investigation_id": investigation_id, "principal_id": "alert:" + investigation_id,
            "user_id": None, "trigger_event_id": received["event_id"], "proof_ref": proof["proof_ref"],
            "source_id": "test-source", "auth_revision": revision, "body_digest": proof["body_digest"],
            "normalized_digest": proof["normalized_digest"], "alertname": signal.alertname,
            "fingerprint": signal.fingerprint, "started_at": signal.started_at}
        assert json.loads(link["target_snapshot_json"]) == target
        assert json.loads(link["resource_snapshot_json"]) == resource and link["binding_fingerprint"] == fingerprint
        assert link["start_policy"] == "automatic_alert" and link["execution"] == "not_started"
        assert link["request_id"] and link["ingress_verified"] == 0
        material = rows()[0]
        root = f"/api/v1/investigations/{investigation_id}/analysis"
        assert http(root, unchanged=True)[0] == 401
        assert http(root, cookie=bob, headers={"X-User-ID": state.users["alice"]}, unchanged=True)[0] == 404
        status, empty, _ = http(root, cookie=alice, expected_audit=[authorization()], unchanged=True)
        assert status == 200 and empty["analysis"]["applicable"]
        validate_response("DshInvestigationAnalysisResponse", empty)
        assert "target" not in empty["analysis"]
        assert empty["analysis"]["resource_target"]["target_id"] == state.target_id
        assert empty["analysis"]["resource_target"]["identity"] == {
            "cluster_id": "cluster-test", "namespace": "shop", "workload_kind": "Deployment", "workload_name": "checkout"}
        assert runtime.inputs == [] and query_count(state) == 0
        assert core.reconcile_due() == 1
        assert len(runtime.inputs) == 1 and query_count(state) == 2
        outbound = runtime.inputs[0]
        assert outbound["purpose"] == "investigation" and outbound["capacity_class"] == "alert"
        assert len(outbound["facts"]) == 1
        fact = outbound["facts"][0]
        assert fact["deployment_target_id"] == state.target_id and fact["binding_fingerprint"] == fingerprint
        assert fact["query_type"] == "k8s.deployment_status.v1"
        with state.database.connect() as conn:
            first_input = dict(conn.execute("SELECT * FROM dsh_investigation_inputs WHERE input_id=?", (outbound["operation_id"],)).fetchone())
            assert first_input["investigation_id"] == investigation_id and first_input["action"] == "start"
            assert first_input["actor_id"] == "system:alert_automation" and first_input["capacity_class"] == "alert"
            assert first_input["runtime_epoch"] == runtime.epoch and first_input["profile_digest"] == runtime.digest
            assert json.loads(first_input["input_json"])["runtime_input"] == outbound
            assert json.loads(first_input["fact_json"]) == outbound["facts"]
            steps = [dict(row) for row in conn.execute("SELECT * FROM evidence_steps ORDER BY sequence")]
            attempts = [dict(row) for row in conn.execute("SELECT * FROM investigation_evidence_attempts ORDER BY attempt_id")]
            assert len(steps) == len(attempts) == 2
            by_id = {row["id"]: row for row in steps}
            ordinary = by_id["prefetch:" + first_input["input_id"]]
            preflight = by_id["preflight:" + first_input["input_id"]]
            assert ordinary["purpose"] == "读取精确绑定的 Deployment 状态" and ordinary["state"] == "succeeded"
            assert ordinary["observed_at"] == datetime.fromisoformat(fact["observed_at"]).timestamp()
            assert fact["observed_at"] == datetime.fromtimestamp(state.now[0], UTC).isoformat().replace("+00:00", "Z")
            assert json.loads(ordinary["evidence_references_json"]) == [fact["fact_id"]]
            assert preflight["purpose"] == "读取 Deployment 动作前置事实" and preflight["state"] == "failed"
            assert preflight["observed_at"] is None and preflight["expires_at"] is None
            assert json.loads(preflight["evidence_references_json"]) == [] and preflight["missing_guidance"]
            assert conn.execute("SELECT count(*) FROM investigation_action_preflights").fetchone()[0] == 0
            scope = {"cluster_id": "cluster-test", "namespace": "shop", "workload_kind": "Deployment", "workload_name": "checkout"}
            assert json.loads(ordinary["scope_json"]) == json.loads(preflight["scope_json"]) == scope
            refs = {}
            for attempt in attempts:
                metadata = json.loads(attempt["metadata_json"])
                refs[metadata["tool_revision"]] = attempt["command_or_call_ref"]
                assert attempt["input_id"] == first_input["input_id"] and attempt["investigation_id"] == investigation_id
                assert attempt["principal_ref"] == principal["principal_id"] and metadata["scope"] == scope
                command = conn.execute("SELECT * FROM connector_commands WHERE id=?", (attempt["command_or_call_ref"],)).fetchone()
                assert command["action"] == "get_resource" and command["status"] == "succeeded"
                queued = conn.execute("SELECT * FROM admin_audit WHERE target_id=? AND action='connector_command_queue'",
                    (command["id"],)).fetchall()
                assert len(queued) == 1 and queued[0]["actor_id"] == principal["principal_id"]
                assert queued[0]["request_id"] == first_input["input_id"]
                assert command["cluster_id"] == "cluster-test" and command["namespace"] == "shop"
                assert json.loads(command["parameters_json"]) == {"resource_kind": "deployments", "name": "checkout", "output": "json"}
            assert refs["k8s.deployment_status@1"] == first_input["command_ref"] == fact["command_ref"]
            assert refs["k8s.deployment_preflight@1"] != first_input["command_ref"]
        status, result, _ = http(root, cookie=alice, expected_audit=[authorization()])
        assert status == 200 and result["analysis"]["result_projected"]
        validate_response("DshInvestigationAnalysisResponse", result)
        assert result["analysis"]["resource_target"] == empty["analysis"]["resource_target"]
        assert result["analysis"]["latest_submission"]["publication"] == "published"
        status, workbench, _ = http(f"/api/v1/incidents/{incident_id}/workbench", cookie=alice, unchanged=True)
        assert status == 200
        validate_response("WorkbenchResponse", workbench)
        assert workbench["judgment"]["evidence_gate_status"] == "incomplete"
        published = rows()[0]
        for table in ("alert_source_proofs", "alert_source_events", "investigation_principals"):
            assert published[table] == material[table]
        assert all(row in published["investigation_events"] for row in material["investigation_events"])
        assert len(published["diagnosis_requests"]) == len(material["diagnosis_requests"]) == 1
        request_before, request_after = material["diagnosis_requests"][0], published["diagnosis_requests"][0]
        assert request_after == {**request_before, "status": "accepted", "outcome": "partial",
            "result_json": request_after["result_json"], "result_hash": request_after["result_hash"], "updated_at": state.now[0]}
        assert request_after["id"] == link["request_id"] and request_after["routing_version"] == "dsh_alert_v1"
        assert hashlib.sha256(request_after["result_json"].encode()).hexdigest() == request_after["result_hash"]
        body = {"action": "continue", "idempotency_key": "continue", "content": "进一步解释",
                "expected_cursor": result["analysis"]["cursor"]}
        assert http(root + "/inputs", cookie=alice, body=body, unchanged=True)[0] == 403
        assert http(root + "/inputs", cookie=alice, csrf=csrf,
                    body={**body, "actor_id": "system:alert_automation"}, unchanged=True)[0] == 400
        assert http(root + "/inputs", cookie=admin, csrf=admin_csrf, body=body,
                    expected_audit=[authorization("admin", denied=True)], unchanged=True)[0] == 404

        def continue_audit(response, _request_id):
            return [authorization(), {"actor_id": state.users["alice"], "target_type": "investigation_analysis",
                "target_id": investigation_id, "action": "dsh_input_dispatch", "reason": "continue",
                "after": {"input_id": response[1]["submission"]["input_id"], "model_revision": runtime.revision,
                          "profile_digest": runtime.digest}, "result": "authorized"}]

        status, receipt, _ = http(root + "/inputs", cookie=alice, csrf=csrf, body=body, expected_audit=continue_audit)
        assert status == 202
        validate_response("DshInvestigationSubmissionResponse", receipt)
        status, replay, _ = http(root + "/inputs", cookie=alice, csrf=csrf, body=body,
                                expected_audit=[authorization()], unchanged=True)
        assert status == 200 and replay["submission"] == receipt["submission"]
        assert len(runtime.inputs) == 2 and query_count(state) == 2
        assert runtime.inputs[1]["facts"] == outbound["facts"]
        with state.database.connect() as conn:
            assert [dict(row) for row in conn.execute("SELECT * FROM evidence_steps ORDER BY sequence")] == steps
            assert [dict(row) for row in conn.execute("SELECT * FROM investigation_evidence_attempts ORDER BY attempt_id")] == attempts
        status, conflict, _ = http(root + "/inputs", cookie=alice, csrf=csrf,
            body={**body, "content": "冲突"}, expected_audit=[authorization()], unchanged=True)
        assert status == 409 and conflict["error"]["code"] == "idempotency_conflict"
        validate_response("DshInvestigationErrorResponse", conflict)
        for action in ("pause", "takeover", "terminate"):
            status, error, _ = http(f"/api/v1/investigations/{investigation_id}/controls", cookie=alice, csrf=csrf,
                body={"action": action, "idempotency_key": action}, unchanged=True)
            assert status == 409 and error["error"]["code"] == "dsh_operation_not_supported"
        # Do not GET analysis here: Runtime's completed view has not been projected by Gateway.
        with state.database.connect() as conn:
            second = dict(conn.execute("SELECT * FROM dsh_investigation_inputs WHERE input_id=?",
                (receipt["submission"]["input_id"],)).fetchone())
            active_link = dict(conn.execute("SELECT * FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone())
            active_round = dict(conn.execute("SELECT * FROM investigations WHERE id=?", (investigation_id,)).fetchone())
            assert second["admission"] == "submitted" and second["projected"] == 0
            assert second["terminal_record_json"] is None and second["publication"] == "pending"
            assert active_link["execution"] == active_round["status"] == "running" and active_round["cycle_id"] == 1
            assert conn.execute("SELECT cycle_id FROM incidents WHERE id=?", (incident_id,)).fetchone()[0] == 1
        status, error, _ = http(f"/api/v1/incidents/{incident_id}/reinvestigate", cookie=alice, csrf=csrf,
                               body={"idempotency_key": "new-round"}, unchanged=True)
        assert status == 409 and error["error"]["code"] == "investigation_active"
        # Reuse the accepted saved topology; this does not restore retired Chat execution.
        chats = ChatSessions(state.database, clock=lambda: state.now[0])
        chat_id = seed_legacy_session(state.database, chats=chats, owner_id=state.users["alice"], idempotency_key="legacy-chat")["id"]
        chat = seed_legacy_branch_history(state.database, chats=chats, owner_id=state.users["alice"], session_id=chat_id,
            case="original", key="msg", contents={"u0": "上下文", "a0": "记录"}).current
        status, error, _ = http(f"/api/v1/chat/sessions/{chat_id}/handoffs", cookie=alice, csrf=csrf,
            body={"message_ids": [chat["messages"][0]["id"]], "idempotency_key": "handoff",
                  "target": {"type": "existing_incident", "incident_id": incident_id}}, unchanged=True)
        assert status == 409 and error["error"]["code"] == "engine_mismatch"
        assert len(runtime.inputs) == 2 and query_count(state) == 2
        final = rows()[0]
        for table in material:
            if table.startswith(("chat_", "dsh_chat_")):
                assert all(row in final[table] for row in material[table])
        for table in ("diagnosis_requests", "alert_source_proofs", "alert_source_events", "investigation_principals"):
            assert final[table] == published[table]
        assert all(row in final["investigation_events"] for row in published["investigation_events"])
        with state.database.connect() as conn:
            assert dict(conn.execute("SELECT * FROM dsh_investigation_inputs WHERE input_id=?", (first_input["input_id"],)).fetchone()) == published["dsh_investigation_inputs"][0]
            assert dict(conn.execute("SELECT * FROM dsh_investigation_inputs WHERE input_id=?", (second["input_id"],)).fetchone()) == second
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()
        assert server.socket.fileno() == -1


def test_legacy_terminal_round_migrates_via_http_and_waits_for_confirm_query(tmp_path, monkeypatch):
    import hashlib
    from contextlib import closing
    from datetime import datetime

    from dsh_investigation_fixtures import configure_source

    from apps.aiops_k8s_gateway.investigation_evidence import InvestigationEvidenceSink
    from apps.aiops_k8s_gateway.investigation_routing import persist_alert_request_in
    from apps.aiops_k8s_gateway.resource_reads import ResourceReads

    state = setup_gateway(tmp_path, monkeypatch)
    sources = configure_source(state, tmp_path)
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database),
        clock=lambda: state.now[0], alert_sources=sources, persist_alert_request_in=persist_alert_request_in)
    incidents.test_sources = sources
    state.reads = ResourceReads(state.database, state.authorization, state.commands, clock=lambda: state.now[0],
        wait_for_result=state.finish_read, acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    runtime = Runtime()
    core = DshInvestigations(state.database, state.reads, runtime, lambda: runtime.digest, authorization=state.authorization,
        process_epoch="http-new-round", automatic_investigation_enabled=True,
        model_status=lambda _: {"readiness": "ready", "configuration_revision": runtime.revision,
            "runtime": {"state": "ready", "active_model_revision": runtime.revision, "runtime_epoch": runtime.epoch}},
        clock=lambda: state.now[0])
    signal = AlertSignal("old-http", "LegacyAlert", "firing", "high", "cluster-test", "shop",
        workload_kind="Deployment", workload_name="checkout", started_at="2026-10-26T00:00:00Z")
    body_bytes = json.dumps({"alerts": [{"fingerprint": signal.fingerprint, "status": signal.status,
        "startsAt": signal.started_at, "labels": {"alertname": signal.alertname, "severity": signal.severity,
            "cluster": signal.cluster_id, "namespace": signal.namespace, "deployment": signal.workload_name}}]}).encode()
    verified = sources.authenticate("test-source", body_bytes,
        {"Authorization": "Bearer fake-dsh-investigation-only-secret"}, "http-new-round-ingress")
    ingested = incidents.ingest_source(verified.signals, verified_ingress=verified, request_id=verified.request_id)
    incident_id = ingested["receipts"][0]["incident_id"]
    old_id = incidents.workbench(incident_id, team_ids=None, actor_capabilities=[])["investigation"]["id"]
    monkeypatch.setattr(gateway_main, "_incident_service", lambda: incidents)
    monkeypatch.setattr(gateway_main, "_dsh_investigations", lambda: core)
    with closing(state.database.connect()) as conn:
        target = state.catalog.read_target_in(conn, state.target_id)
    fingerprint = hashlib.sha256(json.dumps(target, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()

    def rows():
        with closing(state.database.connect()) as conn:
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            tables = [row[0] for row in conn.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            return {table: [dict(row) for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                    for table in tables}

    def unexpected_io(*_args, **_kwargs):
        raise AssertionError("HTTP waiting/replay/refusal must not read resources or call Runtime/model")

    def quiet(path, *, authorization=False, **kwargs):
        before = rows()
        request_id = "http-new-round-quiet-" + str(len(before["admin_audit"])) + "-" + path.rsplit("/", 1)[-1]
        with monkeypatch.context() as guarded:
            for adapter, methods in ((runtime, ("health", "view", "submit")),
                    (core, ("model_status", "admit_profile")),
                    (state.reads, ("read_deployment_status", "read_action_preflight"))):
                for method in methods:
                    guarded.setattr(adapter, method, unexpected_io)
            response = call(base, path, headers={"X-Request-ID": request_id}, **kwargs)
            assert core.reconcile_due() == 0
        after = rows()
        audit = before["admin_audit"]
        expected = []
        if authorization:
            expected = [{"id": audit[-1]["id"] + 1, "actor_id": state.users["alice"],
                "target_type": "resource_read", "target_id": state.target_id, "action": "resource_read_authorize",
                "reason": "k8s.deployment_status.v1", "before_json": None,
                "after_json": json.dumps({"authorizing_binding_ids": [state.role_id], "binding_fingerprint": fingerprint,
                    "command_ref": None, "query_type": "k8s.deployment_status.v1"}, ensure_ascii=False, sort_keys=True),
                "result": "authorized", "request_id": request_id, "created_at": state.now[0]}]
        assert after.pop("admin_audit") == before.pop("admin_audit") + expected
        assert after == before
        return response

    def acquisitions(inv, index, actor):
        material = rows()
        receipt, = [row for row in material["dsh_investigation_inputs"] if row["investigation_id"] == inv]
        outbound = runtime.inputs[index]
        fact, = outbound["facts"]
        assert receipt["input_id"] == outbound["operation_id"] and receipt["actor_id"] == actor
        assert json.loads(receipt["fact_json"]) == [fact]
        assert json.loads(receipt["input_json"])["runtime_input"] == outbound
        assert fact["deployment_target_id"] == state.target_id and fact["binding_fingerprint"] == fingerprint
        link, = [row for row in material["dsh_investigations"] if row["investigation_id"] == inv]
        assert json.loads(link["target_snapshot_json"]) == target
        scope = {key: target[key] for key in ("cluster_id", "namespace", "workload_kind", "workload_name")}
        steps = {row["id"]: row for row in material["evidence_steps"] if row["investigation_id"] == inv}
        attempts = {row["attempt_id"]: row for row in material["investigation_evidence_attempts"]
                    if row["investigation_id"] == inv}
        assert set(steps) == set(attempts) == {prefix + receipt["input_id"] for prefix in ("prefetch:", "preflight:")}
        commands = set()
        for sequence, (prefix, purpose, revision, status) in enumerate((
            ("prefetch:", "读取精确绑定的 Deployment 状态", "k8s.deployment_status@1", "succeeded"),
            ("preflight:", "读取 Deployment 动作前置事实", "k8s.deployment_preflight@1", "failed"),
        ), 1):
            step, attempt = steps[prefix + receipt["input_id"]], attempts[prefix + receipt["input_id"]]
            assert (step["sequence"], step["purpose"], step["state"]) == (sequence, purpose, status)
            assert json.loads(step["scope_json"]) == scope
            assert attempt["input_id"] == receipt["input_id"]
            assert attempt["principal_ref"] == ("alert:" if index == 0 else "user:") + inv
            metadata = json.loads(attempt["metadata_json"])
            assert metadata["scope"] == scope and metadata["tool_revision"] == revision
            assert step["attempt_started_at"] == step["attempt_finished_at"] == state.now[0]
            command, = [row for row in material["connector_commands"] if row["id"] == attempt["command_or_call_ref"]]
            assert (command["action"], command["cluster_id"], command["namespace"], command["status"], command["attempt_count"]) == (
                "get_resource", scope["cluster_id"], scope["namespace"], "succeeded", 1)
            assert json.loads(command["parameters_json"]) == {"resource_kind": "deployments", "name": scope["workload_name"], "output": "json"}
            commands.add(command["id"])
            if prefix == "prefetch:":
                assert receipt["command_ref"] == fact["command_ref"] == command["id"]
                assert step["observed_at"] == datetime.fromisoformat(fact["observed_at"]).timestamp()
                assert json.loads(step["result"]) == fact["data"]
                assert json.loads(step["evidence_references_json"]) == [fact["fact_id"]]
            else:
                assert command["id"] != fact["command_ref"] and attempt["fact_digest"] is None
                assert step["observed_at"] is step["expires_at"] is step["result"] is None
                assert json.loads(step["evidence_references_json"]) == [] and step["missing_guidance"]
        assert len(commands) == 2 and material["investigation_action_preflights"] == []
        return commands

    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    try:
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        alice, csrf = login(base, "alice")
        bob, bob_csrf = login(base, "bob")
        path = f"/api/v1/incidents/{incident_id}/reinvestigate"
        body = {"idempotency_key": "http-new-round"}
        # These refuse before any automatic input has been dispatched.
        for expected, credentials in ((401, {}), (403, {"cookie": alice}),
                (403, {"cookie": bob, "csrf": bob_csrf})):
            before = rows()
            assert call(base, path, body=body, **credentials)[0] == expected
            assert rows() == before
        initial = rows()
        status, error, _ = call(base, path, cookie=alice, csrf=csrf, body=body)
        assert status == 409 and error["error"]["code"] == "investigation_active"
        assert rows() == initial
        status, error, _ = call(base, f"/api/v1/investigations/{old_id}/controls", cookie=alice, csrf=csrf,
            body={"action": "terminate", "idempotency_key": "terminate"})
        assert status == 409 and error["error"]["code"] == "dsh_operation_not_supported"
        assert rows() == initial and runtime.inputs == [] and query_count(state) == 0
        # A Source-owned round becomes terminal only through its actual input/result publication.
        assert core.reconcile_due() == 1
        old_root = f"/api/v1/investigations/{old_id}/analysis"
        status, old_view, _ = call(base, old_root, cookie=alice)
        assert status == 200 and old_view["analysis"]["result_projected"]
        first_commands = acquisitions(old_id, 0, "system:alert_automation")
        original = rows()
        source_request, = original["diagnosis_requests"]
        assert source_request["investigation_id"] == old_id and source_request["status"] == "accepted"
        assert source_request["routing_version"] == "dsh_alert_v1" and source_request["attempt_count"] == 0
        assert source_request["result_hash"] == hashlib.sha256(source_request["result_json"].encode()).hexdigest()
        assert len(runtime.inputs) == 1
        status, created, _ = call(base, path, cookie=alice, csrf=csrf, body=body)
        assert status == 200
        validate_response("InvestigationResponse", created)
        new_id = created["investigation"]["id"]
        assert created["investigation"] == {"id": new_id, "incident_id": incident_id, "sequence": 2, "status": "queued"}
        after_create = rows()
        changed = {table for table in original if original[table] != after_create[table]}
        assert changed == {"investigations", "dsh_investigations", "investigation_principals", "investigation_events"}
        for table in changed:
            assert after_create[table][:-1] == original[table] and len(after_create[table]) == len(original[table]) + 1
        old_link, new_link = after_create["dsh_investigations"]
        assert new_link["native_id"] != old_link["native_id"] and new_link["request_id"] is None
        assert new_link["start_policy"] == "explicit" and new_link["execution"] == "not_started"
        assert new_link["profile_digest"] is None and json.loads(new_link["target_snapshot_json"]) == target
        assert after_create["investigation_principals"][-1]["user_id"] == state.users["alice"]
        assert after_create["investigations"][-1]["cycle_id"] == after_create["incidents"][0]["cycle_id"] == 1
        root = f"/api/v1/investigations/{new_id}/analysis"
        for _ in range(2):
            status, view, _ = quiet(root, cookie=alice, authorization=True)
            assert status == 200
            validate_response("DshInvestigationAnalysisResponse", view)
            assert view["analysis"]["start_policy"] == "explicit" and view["analysis"]["execution"] == "not_started"
            assert view["analysis"]["latest_submission"] is None and view["analysis"]["allowed_actions"] == ["confirm_query"]
        status, replay, _ = quiet(path, cookie=alice, csrf=csrf, body=body)
        assert status == 200 and replay["investigation"] == created["investigation"]
        status, error, _ = quiet(path, cookie=alice, csrf=csrf, body={"idempotency_key": "another-key"})
        assert status == 409 and error["error"]["code"] == "investigation_active"
        assert len(runtime.inputs) == 1 and query_count(state) == len(first_commands)
        with closing(state.database.connect()) as conn:
            assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs WHERE investigation_id=?", (new_id,)).fetchone()[0] == 0
        status, receipt, _ = call(base, root + "/inputs", cookie=alice, csrf=csrf, body={
            "action": "confirm_query", "idempotency_key": "confirm", "content": "查询当前资源", "expected_cursor": None})
        assert status == 202
        validate_response("DshInvestigationSubmissionResponse", receipt)
        second_commands = acquisitions(new_id, 1, state.users["alice"])
        assert second_commands.isdisjoint(first_commands)
        status, view, _ = call(base, root, cookie=alice)
        assert status == 200 and view["analysis"]["result_projected"]
        status, replay, _ = quiet(path, cookie=alice, csrf=csrf, body=body)
        assert status == 200 and replay["investigation"] == {**created["investigation"], "status": "completed"}
        final = rows()
        for table, saved in original.items():
            if table not in {"admin_audit", "incidents", "investigations", "dsh_investigations"}:
                assert final[table][:len(saved)] == saved
        assert final["diagnosis_requests"] == original["diagnosis_requests"] == [source_request]
        for table in ("investigations", "dsh_investigations"):
            assert final[table][0] == original[table][0]
        assert len(runtime.inputs) == 2 and query_count(state) == len(first_commands | second_commands) == 4
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive() and server.socket.fileno() == -1


def test_e_legacy_terminal_http_read_is_bounded_authorized_and_old_input_cannot_continue_without_listener(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from aiops.contracts.dsh import validate
    from apps.aiops_k8s_gateway.dsh_investigation_http import DshInvestigationHTTPAdapter
    from test_gateway_dsh_investigation_cutover import old_input
    state, _, core, runtime, _, inv = old_input(tmp_path, monkeypatch)
    session = state.session()
    responses = []
    path = f'/api/v1/investigations/{inv}/analysis'
    handler = SimpleNamespace(command='GET',path=path,headers={},session=session,
        write_json=lambda status,body:responses.append((status,body)))
    adapter = DshInvestigationHTTPAdapter(core,lambda h:(h.session,'cookie'),lambda *_:True,
        lambda _:'e-http',lambda code,message,request:{'request_id':request,'status':'failed','service':'gateway',
            'error':{'code':code,'message':message}})
    assert adapter.dispatch(handler,path)
    assert responses[-1][0] == 200
    response = validate('DshInvestigationAnalysisResponse', responses[-1][1])
    validate_response('DshInvestigationAnalysisResponse', responses[-1][1])
    legacy = response['analysis']['legacy_terminal']
    assert legacy['publication'] == 'withheld_legacy_cutover' and legacy['result_text']
    assert response['analysis']['allowed_actions'] == []
    handler.command,handler.path,handler.headers = 'POST',path+'/inputs',{'Content-Length':'100'}
    handler.read_json_body = lambda:dict(action='continue',content='禁止旧轮继续',idempotency_key='old',expected_cursor=None)
    assert adapter.dispatch(handler,handler.path)
    assert responses[-1][0] == 409 and responses[-1][1]['error']['code'] == 'dsh_operation_not_supported'
    handler.command,handler.path,handler.headers = 'GET',path,{}
    runtime.before_view = lambda:state.sessions.revoke(session.token)
    assert adapter.dispatch(handler,path)
    assert responses[-1][0] == 401 and 'result_text' not in json.dumps(responses[-1][1])


def test_x1_v2_receipt_and_registered_proposal_are_strict_over_http_without_listener(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from apps.aiops_k8s_gateway.dsh_investigation_http import DshInvestigationHTTPAdapter
    from dsh_investigation_fixtures import ingest, current_view
    from test_gateway_dsh_investigation_cutover import setup_evidence
    from test_gateway_investigation_candidates import register_action, propose
    state, incidents, core, runtime = setup_evidence(tmp_path)
    _, reference = register_action(state)
    incident, inv = ingest(incidents,monkeypatch)
    core.reconcile_due()
    reads_after_start = query_count(state)
    assert reads_after_start == 2  # Ordinary snapshot plus independent action preflight.
    with state.database.connect() as conn:
        original = conn.execute('SELECT input_id,command_ref FROM dsh_investigation_inputs WHERE investigation_id=?', (inv,)).fetchone()
        preflight = conn.execute('''SELECT s.purpose,s.state,s.observed_at,s.evidence_references_json,a.command_or_call_ref
            FROM evidence_steps s JOIN investigation_evidence_attempts a
              ON a.investigation_id=s.investigation_id AND a.attempt_id=s.id
            WHERE a.attempt_id=?''', ('preflight:'+original['input_id'],)).fetchone()
        assert preflight['purpose'] == '读取 Deployment 动作前置事实'
        # The fixture has no explicit spec.paused/replicas; it cannot fabricate a preflight fact.
        assert preflight['state'] == 'failed' and preflight['observed_at'] is None
        assert json.loads(preflight['evidence_references_json']) == []
        assert preflight['command_or_call_ref'] and preflight['command_or_call_ref'] != original['command_ref']
    propose(runtime,reference)
    responses = []
    path = f'/api/v1/investigations/{inv}/analysis'
    handler = SimpleNamespace(command='GET',path=path,headers={},session=state.session(),
        write_json=lambda status,body:responses.append((status,body)))
    adapter = DshInvestigationHTTPAdapter(core,lambda h:(h.session,'cookie'),lambda *_:True,
        lambda _:'x1-http',lambda code,message,request:{'request_id':request,'status':'failed','service':'gateway',
            'error':{'code':code,'message':message}})
    assert adapter.dispatch(handler,path) and responses[-1][0] == 200
    validate_response('DshInvestigationAnalysisResponse',responses[-1][1])
    analysis = responses[-1][1]['analysis']
    assert analysis['result_projected'] and analysis['latest_submission']['expected_result_schema'] == 'investigation.v2'
    workbench = incidents.workbench(incident,team_ids=None,actor_capabilities=[])
    validate_response('RecommendedAction',workbench['recommended_actions'][0])
    assert workbench['recommended_actions'][0]['action_reference'] == reference
    handler.command,handler.path,handler.headers = 'POST',path+'/inputs',{'Content-Length':'100'}
    handler.read_json_body = lambda:dict(action='continue',content='Explain',idempotency_key='x1-next',expected_cursor=analysis['cursor'])
    assert adapter.dispatch(handler,handler.path) and responses[-1][0] == 202
    validate_response('DshInvestigationSubmissionResponse',responses[-1][1])
    answer = json.loads(current_view(runtime)['result']['text'])
    answer['schema_version'] = 'investigation.v1'
    del answer['recommendations'][0]['action_reference']
    current_view(runtime)['result']['text'] = json.dumps(answer)
    handler.command,handler.path,handler.headers = 'GET',path,{}
    assert adapter.dispatch(handler,path) and responses[-1][0] == 200
    validate_response('DshInvestigationAnalysisResponse',responses[-1][1])
    assert responses[-1][1]['analysis']['error_code'] == 'invalid_output'
    assert not responses[-1][1]['analysis']['result_projected']
    assert len(incidents.workbench(incident,team_ids=None,actor_capabilities=[])['recommended_actions']) == 1
    assert len(runtime.inputs) == 2 and query_count(state) == reads_after_start
