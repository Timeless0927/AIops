"""Legacy message Handoff creates an independent, explicitly started dsh Investigation."""

import hashlib
import json
from chat_history_fixtures import (seed_legacy_branch_history, seed_legacy_session, seed_legacy_attachment,
                                   seed_committed_handoff, read_committed_handoff, legacy_payload)
from types import SimpleNamespace

import pytest

from apps.aiops_k8s_gateway.chat_attachments import ChatAttachments
from apps.aiops_k8s_gateway.chat_handoffs import ChatHandoffs
from apps.aiops_k8s_gateway.chat_scope import freeze_chat_scope
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigationError
from apps.aiops_k8s_gateway.incident import IncidentError
from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents
from dsh_handoff_fixtures import counts
from dsh_investigation_fixtures import query_count
from test_gateway_dsh_investigation_cutover import setup_evidence as setup


def first_query(key="explicit-first"):
    return {"action": "confirm_query", "content": "查询当前资源并分析人工交接材料",
            "idempotency_key": key, "expected_cursor": None}


@pytest.fixture
def legacy(tmp_path):
    state, incidents, core, runtime = setup(tmp_path)
    session = state.session()
    actor_id = session.actor.actor_id
    chats = ChatSessions(state.database, clock=lambda: state.now[0])
    chat_id = seed_legacy_session(state.database, chats=chats, owner_id=actor_id, idempotency_key="legacy-source")["id"]
    files = ChatAttachments(state.database, scanner=lambda _: True, clock=lambda: state.now[0])
    content = b"synthetic-4a-attachment\n"
    ready = seed_legacy_attachment(state.database, owner_id=actor_id, session_id=chat_id, content=content)
    chat = seed_legacy_branch_history(state.database, chats=chats, owner_id=actor_id, session_id=chat_id, case="original", key='message', contents={"u0": 'synthetic-4a-user-context', "a0": 'synthetic-4a-assistant-context'}, attachment_id=ready['id']).current
    scope = freeze_chat_scope({"deployment_target_id": state.target_id}, workspace=state.catalog.list_for_actor(
        team_ids={state.team_id}, connector_status=state.enrollments.public_status()))
    handoffs = ChatHandoffs(state.database, clock=lambda: state.now[0])
    request = {"actor_id": actor_id, "session_id": chat_id, "message_ids": [item["id"] for item in chat["messages"]],
               "idempotency_key": "legacy-new-target", "team_ids": {state.team_id},
               "problem_summary": "合成 4a 人工问题", "frozen_scope": scope}
    return SimpleNamespace(state=state, incidents=incidents, core=core, runtime=runtime, session=session,
                           chats=chats, chat=chat, files=files, ready=ready, handoffs=handoffs, request=request)


def test_legacy_handoff_waits_without_io_then_confirm_queries_once_and_retains_material(legacy, monkeypatch):
    env, state = legacy, legacy.state
    before = counts(state)

    def unexpected_io(*_args, **_kwargs):
        pytest.fail("Handoff, GET and automatic reconcile must not call runtime, model or Connector input")

    with monkeypatch.context() as guarded:
        for method in ("health", "view", "submit"):
            guarded.setattr(env.runtime, method, unexpected_io)
        guarded.setattr(env.core, "model_status", unexpected_io)
        guarded.setattr(env.core, "admit_profile", unexpected_io)
        guarded.setattr(state.reads, "read_deployment_status", unexpected_io)
        accepted = seed_committed_handoff(state.database, **env.request)
        investigation_id = accepted["investigation_id"]
        after = counts(state)
        assert after["incidents"] == before["incidents"] + 1
        assert after["investigations"] == before["investigations"] + 1
        assert after["dsh_investigations"] == before["dsh_investigations"] + 1
        assert after["diagnosis_requests"] == before["diagnosis_requests"] == 0
        for _ in range(2):
            view = env.core.analysis(env.session, investigation_id, request_id="waiting")
            assert view["start_policy"] == "explicit" and view["execution"] == "not_started"
            assert view["allowed_actions"] == ["confirm_query"]
            assert view["latest_submission"] is None and view["cursor"] is None
            assert env.core.reconcile_due() == 0
        assert counts(state) == after
        with state.database.connect() as conn:
            assert conn.execute("SELECT count(*) FROM evidence_steps").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM recommended_actions").fetchone()[0] == 0
        assert env.runtime.inputs == [] and query_count(state) == 0

    assert set(accepted) == {"id", "chat_session_id", "target_type", "incident_id", "investigation_id",
                            "selected_message_ids", "created_at", "idempotent"}
    assert accepted["selected_message_ids"] == env.request["message_ids"]
    source = legacy_payload(state.database, chats=env.chats, owner_id=env.request["actor_id"], session_id=env.request["session_id"])
    assert source["engine"] == "diagnosis" and source["messages"] == env.chat["messages"]
    with state.database.connect() as conn:
        link = conn.execute("SELECT * FROM dsh_investigations").fetchone()
        assert link["request_id"] is None and link["ingress_verified"] == 0
        assert link["native_id"] != source["id"]
        assert conn.execute("SELECT native_selection_json FROM chat_handoffs").fetchone()[0] is None
        assert conn.execute("SELECT count(*) FROM dsh_chat_links").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM dsh_chat_inputs").fetchone()[0] == 0
        pin = conn.execute("SELECT * FROM chat_handoff_attachments").fetchone()
        assert pin["source_message_id"] == env.request["message_ids"][0]
        assert pin["source_input_id"] is None and pin["sha256"] == env.ready["sha256"]
    assertions = [event for event in InvestigationEvents(state.database).list(investigation_id)["events"]
                  if event["type"] == "human_input.assertion"]
    assert [item["payload"]["chat_message_id"] for item in assertions] == env.request["message_ids"]
    assert [item["payload"]["chat_role"] for item in assertions] == ["user", "assistant"]
    assert assertions[0]["payload"]["attachments"][0]["sha256"] == env.ready["sha256"]

    env.chats.delete(env.request["actor_id"], source["id"], idempotency_key="delete-source")
    env.files.collect_garbage()
    blob = state.database.db_path.parent / "chat-attachments" / "blobs" / env.ready["sha256"]
    assert blob.read_bytes() == b"synthetic-4a-attachment\n"
    assert hashlib.sha256(blob.read_bytes()).hexdigest() == env.ready["sha256"]
    assert read_committed_handoff(state.database, **env.request) == {**accepted, "idempotent": True}
    receipt, created = env.core.submit_input(env.session, investigation_id, first_query(), request_id="confirm")
    assert created and receipt["admission"] == "submitted"
    assert len(env.runtime.inputs) == 1 and query_count(state) == 2
    outbound = env.runtime.inputs[0]
    assert outbound["purpose"] == "investigation"
    assert len(outbound["facts"]) == 1
    fact = outbound["facts"][0]
    assert fact["deployment_target_id"] == state.target_id
    assert fact["query_type"] == "k8s.deployment_status.v1"
    with state.database.connect() as conn:
        saved = dict(conn.execute("SELECT * FROM dsh_investigation_inputs").fetchone())
        steps = [dict(row) for row in conn.execute("SELECT * FROM evidence_steps ORDER BY sequence")]
        attempts = [dict(row) for row in conn.execute("SELECT * FROM investigation_evidence_attempts ORDER BY attempt_id")]
        assert len(steps) == len(attempts) == 2
        by_id = {row["id"]: row for row in steps}
        ordinary = by_id["prefetch:" + receipt["input_id"]]
        preflight = by_id["preflight:" + receipt["input_id"]]
        assert ordinary["purpose"] == "读取精确绑定的 Deployment 状态" and ordinary["state"] == "succeeded"
        assert json.loads(ordinary["evidence_references_json"]) == [fact["fact_id"]]
        assert ordinary["observed_at"] == state.now[0]
        assert preflight["purpose"] == "读取 Deployment 动作前置事实" and preflight["state"] == "failed"
        assert preflight["observed_at"] is None and preflight["expires_at"] is None
        assert json.loads(preflight["evidence_references_json"]) == []
        assert preflight["missing_guidance"]
        expected_scope = {"cluster_id": "cluster-test", "namespace": "shop",
                          "workload_kind": "Deployment", "workload_name": "checkout"}
        assert json.loads(ordinary["scope_json"]) == json.loads(preflight["scope_json"]) == expected_scope
        assert fact["binding_fingerprint"] == link["binding_fingerprint"]
        assert conn.execute("SELECT count(*) FROM investigation_action_preflights").fetchone()[0] == 0
        ordinary_attempt = next(row for row in attempts if row["attempt_id"] == ordinary["id"])
        preflight_attempt = next(row for row in attempts if row["attempt_id"] == preflight["id"])
        assert json.loads(ordinary_attempt["metadata_json"])["tool_revision"] == "k8s.deployment_status@1"
        assert json.loads(preflight_attempt["metadata_json"])["tool_revision"] == "k8s.deployment_preflight@1"
        assert ordinary_attempt["command_or_call_ref"] == saved["command_ref"] == fact["command_ref"]
        assert preflight_attempt["command_or_call_ref"] != saved["command_ref"]
        for attempt in attempts:
            assert attempt["input_id"] == receipt["input_id"] and attempt["investigation_id"] == investigation_id
            assert json.loads(attempt["metadata_json"])["scope"] == expected_scope
            command = conn.execute("SELECT * FROM connector_commands WHERE id=?",
                                   (attempt["command_or_call_ref"],)).fetchone()
            assert command["action"] == "get_resource" and command["status"] == "succeeded"
            assert command["cluster_id"] == "cluster-test" and command["namespace"] == "shop"
            assert json.loads(command["parameters_json"]) == {
                "resource_kind": "deployments", "name": "checkout", "output": "json"}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    for marker in ("synthetic-4a-user-context", "synthetic-4a-assistant-context"):
        assert marker in outbound["content"] and marker not in json.dumps(outbound["facts"])
    with state.database.connect() as conn:
        frozen = json.loads(conn.execute("SELECT input_json FROM dsh_investigation_inputs").fetchone()[0])
        assert [item["event_id"] for item in frozen["human_input"]["items"]] == [item["id"] for item in assertions]
    assert env.core.submit_input(env.session, investigation_id, first_query(), request_id="duplicate") == (receipt, False)
    complete = env.core.analysis(env.session, investigation_id, request_id="complete")
    assert complete["result_projected"]
    assert complete["latest_submission"]["publication"] == "published"
    assert env.core.reconcile_due() == 0
    assert read_committed_handoff(state.database, **env.request) == {**accepted, "idempotent": True}
    assert len(env.runtime.inputs) == 1 and query_count(state) == 2
    assert counts(state)["diagnosis_requests"] == 0

    with state.database.connect() as conn:
        assert [dict(row) for row in conn.execute("SELECT * FROM evidence_steps ORDER BY sequence")] == steps
    continued, created = env.core.submit_input(env.session, investigation_id, {
        "action": "continue", "content": "解释原快照", "expected_cursor": complete["cursor"],
        "idempotency_key": "continue-same-facts"}, request_id="continue")
    assert created and continued["admission"] == "submitted"
    assert env.core.analysis(env.session, investigation_id, request_id="continued")["result_projected"]
    assert len(env.runtime.inputs) == 2 and query_count(state) == 2
    assert env.runtime.inputs[1]["facts"] == outbound["facts"]
    with state.database.connect() as conn:
        assert [dict(row) for row in conn.execute("SELECT * FROM evidence_steps ORDER BY sequence")] == steps
        assert [dict(row) for row in conn.execute("SELECT * FROM investigation_evidence_attempts ORDER BY attempt_id")] == attempts
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []




def test_committed_legacy_new_target_receipt_is_replayed_without_rerouting(legacy, monkeypatch):
    env, state = legacy, legacy.state
    request = env.request
    incident_id, investigation_id = "incident-committed", "investigation-committed"
    digest = hashlib.sha256(json.dumps({"chat_session_id": request["session_id"],
        "message_ids": sorted(request["message_ids"]), "target_type": "user_created_incident",
        "target": {"problem_summary": request["problem_summary"], "scope": request["frozen_scope"]["selection"]}},
        ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    incident = {
        "id": incident_id, "title": request["problem_summary"], "severity": "medium", "status": "active",
        "created_at": 1000.0, "updated_at": 1000.0, "cluster_id": "cluster-test", "namespace": "shop",
        "alertname": "UserReport", "binding_status": "bound", "correlation_key": None,
        "deployment_target_id": state.target_id, "resource_binding_id": state.binding_id,
        "binding_revision": 1, "service_id": state.service_id, "team_id": state.team_id,
        "workload_kind": "Deployment", "workload_name": "checkout", "revision": 1,
        "lifecycle_state": "firing", "resolved_at": None, "reopened_at": None,
        "evidence_revision": 0, "origin": "user", "cycle_id": None,
    }
    investigation = {"id": investigation_id, "incident_id": incident_id, "sequence": 1,
        "status": "queued", "created_at": 1000.0, "updated_at": 1000.0, "cycle_id": None}
    original_request = {"id": "request-committed", "investigation_id": investigation_id,
        "status": "pending", "attempt_count": 0, "next_attempt_at": 1000.0, "deadline_at": 1900.0,
        "last_error": None, "result_hash": None, "result_json": None, "outcome": None,
        "created_at": 1000.0, "updated_at": 1000.0, "accepted_at": None, "routing_version": "legacy_v1"}
    handoff = {"id": "handoff-committed", "actor_id": request["actor_id"],
        "chat_session_id": request["session_id"], "idempotency_key": request["idempotency_key"],
        "request_hash": digest, "target_type": "user_created_incident", "incident_id": incident_id,
        "investigation_id": investigation_id, "selected_message_ids_json": json.dumps(request["message_ids"]),
        "created_at": state.now[0], "native_selection_json": None}
    lifecycle = '{"from":null,"reason":"user_handoff","to":"queued"}'
    assertion = json.dumps({"content": "synthetic-committed-context", "source": "chat_handoff",
        "chat_message_id": request["message_ids"][0]}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    original_events = [
        {"investigation_id": investigation_id, "event_id": 1, "idempotency_key": "lifecycle:queued",
         "event_type": "investigation.lifecycle", "actor_id": None, "payload_json": lifecycle,
         "content_hash": hashlib.sha256(f"investigation.lifecycle\0\0{lifecycle}".encode()).hexdigest(),
         "created_at": 1000.0},
        {"investigation_id": investigation_id, "event_id": 2, "idempotency_key": "committed-human-input",
         "event_type": "human_input.assertion", "actor_id": request["actor_id"], "payload_json": assertion,
         "content_hash": hashlib.sha256(
             f"human_input.assertion\0{request['actor_id']}\0{assertion}".encode()).hexdigest(), "created_at": 1000.0},
    ]
    with state.database.connect() as conn:
        for table, rows in (("incidents", [incident]), ("investigations", [investigation]),
                            ("diagnosis_requests", [original_request]), ("chat_handoffs", [handoff]),
                            ("investigation_events", original_events)):
            for row in rows:
                columns = ",".join(row)
                conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({','.join(':' + key for key in row)})", row)
                if table == "incidents":
                    # Current INSERT initializes new cycles; restore the saved pre-cycle NULL.
                    conn.execute("UPDATE incidents SET cycle_id=NULL WHERE id=?", (incident_id,))
                where = ("investigation_id=? AND event_id=?" if table == "investigation_events" else "id=?")
                values = ((investigation_id, row["event_id"]) if table == "investigation_events" else (row["id"],))
                saved = conn.execute(f"SELECT * FROM {table} WHERE {where}", values).fetchone()
                assert dict(saved) == row
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    history = InvestigationEvents(state.database).list(investigation_id)

    def saved_rows():
        with state.database.connect() as conn:
            tables = [row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            business = {table: sorted((tuple(row) for row in conn.execute(f'SELECT * FROM "{table}"')), key=repr)
                        for table in tables if table != "admin_audit"}
            audit = [dict(row) for row in conn.execute("SELECT * FROM admin_audit ORDER BY id")]
            return business, audit

    def unexpected_io(*_args, **_kwargs):
        pytest.fail("Historical receipt and unknown-cycle rejection must not read runtime, model or Connector")

    with monkeypatch.context() as guarded:
        for method in ("health", "view", "submit"):
            guarded.setattr(env.runtime, method, unexpected_io)
        guarded.setattr(env.core, "model_status", unexpected_io)
        guarded.setattr(env.core, "admit_profile", unexpected_io)
        guarded.setattr(state.reads, "read_deployment_status", unexpected_io)
        env.chats.delete(request["actor_id"], request["session_id"], idempotency_key="delete-source")
        before = counts(state)
        before_rows, before_audit = saved_rows()
        replay = read_committed_handoff(state.database, **request)
        assert replay == {"id": "handoff-committed", "chat_session_id": request["session_id"],
            "target_type": "user_created_incident", "incident_id": incident_id, "investigation_id": investigation_id,
            "selected_message_ids": request["message_ids"], "created_at": state.now[0], "idempotent": True}
        assert counts(state) == before and before["dsh_investigations"] == 0
        assert saved_rows() == (before_rows, before_audit)
        assert InvestigationEvents(state.database).list(investigation_id) == history
        with state.database.connect() as conn:
            assert dict(conn.execute("SELECT * FROM diagnosis_requests").fetchone()) == original_request
            assert [dict(row) for row in conn.execute(
                "SELECT * FROM investigation_events WHERE investigation_id=? ORDER BY event_id",
                (investigation_id,))] == original_events
        InvestigationEvents(state.database, clock=lambda: state.now[0]).control(
            investigation_id, action="terminate", actor_id=request["actor_id"], idempotency_key="terminate-old")
        for key in ("legacy-next-round", "legacy-next-round", "legacy-different-round"):
            business, audit = saved_rows()
            with pytest.raises(IncidentError) as rejected:
                env.incidents.reinvestigate(incident_id, session=env.session, idempotency_key=key)
            assert rejected.value.code == "scope_changed"
            assert str(rejected.value) == "New Investigation requires a known Incident cycle"
            after_business, after_audit = saved_rows()
            assert after_business == business
            assert after_audit == audit  # The Incident Module does not emit rejection audit.
            assert read_committed_handoff(state.database, **request) == replay
            assert saved_rows() == (business, audit)
        with state.database.connect() as conn:
            assert dict(conn.execute("SELECT * FROM diagnosis_requests").fetchone()) == original_request
            events = [dict(row) for row in conn.execute(
                "SELECT * FROM investigation_events WHERE investigation_id=? ORDER BY event_id", (investigation_id,))]
            assert events[:2] == original_events and len(events) == 3
            assert events[2]["event_type"] == "investigation.lifecycle"
            assert json.loads(events[2]["payload_json"]) == {
                "from": "queued", "to": "terminated", "reason": "human_terminate"}
            assert conn.execute("SELECT cycle_id FROM incidents WHERE id=?", (incident_id,)).fetchone()[0] is None
            assert conn.execute("SELECT cycle_id FROM investigations WHERE id=?", (investigation_id,)).fetchone()[0] is None
            assert conn.execute("SELECT count(*) FROM dsh_investigations").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs").fetchone()[0] == 0
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert env.runtime.inputs == [] and query_count(state) == 0


def test_existing_dsh_target_and_reinvestigate_still_refuse_legacy_handoff(legacy, monkeypatch):
    env, state = legacy, legacy.state
    accepted = seed_committed_handoff(state.database, **env.request)
    incident_id, old = accepted["incident_id"], accepted["investigation_id"]

    def rows():
        with state.database.connect() as conn:
            tables = [row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            business = {table: sorted((dict(row) for row in conn.execute(f'SELECT * FROM "{table}"')), key=repr)
                        for table in tables if table != "admin_audit"}
            audit = [dict(row) for row in conn.execute("SELECT * FROM admin_audit ORDER BY id")]
            return business, audit

    def unexpected_io(*_args, **_kwargs):
        pytest.fail("Active rejection, new-round creation and waiting must not read Runtime, model or Connector")

    def guard_io(guarded):
        for method in ("health", "view", "submit"):
            guarded.setattr(env.runtime, method, unexpected_io)
        guarded.setattr(env.core, "model_status", unexpected_io)
        guarded.setattr(env.core, "admit_profile", unexpected_io)
        guarded.setattr(state.reads, "read_deployment_status", unexpected_io)

    before = counts(state)
    material, _ = rows()
    with state.database.connect() as conn:
        assert conn.execute("SELECT cycle_id FROM incidents WHERE id=?", (incident_id,)).fetchone()[0] == 1
        saved_old = dict(conn.execute("SELECT * FROM investigations WHERE id=?", (old,)).fetchone())
        old_link = dict(conn.execute("SELECT * FROM dsh_investigations WHERE investigation_id=?", (old,)).fetchone())
        assert saved_old["cycle_id"] == 1 and saved_old["status"] == "queued"
    with monkeypatch.context() as guarded:
        guard_io(guarded)
        baseline = rows()
        assert not hasattr(env.handoffs, "execute")
        assert rows() == baseline
        for key in ("dsh-next-round", "dsh-next-round", "active-other-key"):
            baseline = rows()
            with pytest.raises(IncidentError) as reinvestigate:
                env.incidents.reinvestigate(incident_id, session=env.session, idempotency_key=key)
            assert reinvestigate.value.code == "investigation_active"
            assert rows() == baseline
        assert counts(state) == before and env.runtime.inputs == [] and query_count(state) == 0

    receipt, created = env.core.submit_input(env.session, old, first_query(), request_id="known-confirm")
    assert created and receipt["admission"] == "submitted"
    terminal = env.core.analysis(env.session, old, request_id="known-terminal")
    assert terminal["execution"] == "completed" and terminal["result_projected"]
    assert terminal["latest_submission"]["input_id"] == receipt["input_id"]
    assert terminal["latest_submission"]["publication"] == "published"
    assert env.core.reconcile_due() == 0
    assert len(env.runtime.inputs) == 1 and query_count(state) == 2
    outbound = env.runtime.inputs[0]
    assert outbound["purpose"] == "investigation" and len(outbound["facts"]) == 1
    fact = outbound["facts"][0]
    assert fact["deployment_target_id"] == state.target_id
    assert fact["binding_fingerprint"] == old_link["binding_fingerprint"]
    assert fact["query_type"] == "k8s.deployment_status.v1"
    with state.database.connect() as conn:
        saved = dict(conn.execute("SELECT * FROM dsh_investigation_inputs WHERE input_id=?",
                                  (receipt["input_id"],)).fetchone())
        assert saved["investigation_id"] == old and saved["projected"] == 1
        assert saved["actor_id"] == env.session.actor.actor_id
        proof = json.loads(saved["terminal_record_json"])
        assert proof["native_id"] == old_link["native_id"]
        assert saved["runtime_epoch"] == env.runtime.epoch and saved["profile_digest"] == env.runtime.digest
        assert conn.execute("SELECT status FROM investigations WHERE id=?", (old,)).fetchone()[0] == "completed"
        assert not env.core.has_unresolved_in(conn, incident_id)
        steps = {row["id"]: dict(row) for row in conn.execute(
            "SELECT * FROM evidence_steps WHERE investigation_id=?", (old,))}
        attempts = [dict(row) for row in conn.execute(
            "SELECT * FROM investigation_evidence_attempts WHERE investigation_id=?", (old,))]
        assert len(steps) == len(attempts) == 2
        ordinary, preflight = steps["prefetch:" + receipt["input_id"]], steps["preflight:" + receipt["input_id"]]
        assert ordinary["purpose"] == "读取精确绑定的 Deployment 状态" and ordinary["state"] == "succeeded"
        assert json.loads(ordinary["evidence_references_json"]) == [fact["fact_id"]]
        assert ordinary["observed_at"] == state.now[0]
        assert preflight["purpose"] == "读取 Deployment 动作前置事实" and preflight["state"] == "failed"
        assert preflight["observed_at"] is None and preflight["expires_at"] is None
        assert json.loads(preflight["evidence_references_json"]) == [] and preflight["missing_guidance"]
        expected_scope = {"cluster_id": "cluster-test", "namespace": "shop",
                          "workload_kind": "Deployment", "workload_name": "checkout"}
        assert json.loads(ordinary["scope_json"]) == json.loads(preflight["scope_json"]) == expected_scope
        assert conn.execute("SELECT count(*) FROM investigation_action_preflights").fetchone()[0] == 0
        refs = {}
        for attempt in attempts:
            meta = json.loads(attempt["metadata_json"])
            assert attempt["input_id"] == receipt["input_id"] and meta["scope"] == expected_scope
            refs[meta["tool_revision"]] = attempt["command_or_call_ref"]
            command = conn.execute("SELECT * FROM connector_commands WHERE id=?",
                                   (attempt["command_or_call_ref"],)).fetchone()
            assert command["action"] == "get_resource" and command["status"] == "succeeded"
            assert command["cluster_id"] == "cluster-test" and command["namespace"] == "shop"
            assert json.loads(command["parameters_json"]) == {
                "resource_kind": "deployments", "name": "checkout", "output": "json"}
        assert refs["k8s.deployment_status@1"] == saved["command_ref"] == fact["command_ref"]
        assert refs["k8s.deployment_preflight@1"] != saved["command_ref"]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    for marker in ("synthetic-4a-user-context", "synthetic-4a-assistant-context"):
        assert marker in outbound["content"] and marker not in json.dumps(outbound["facts"])
    terminal_rows, terminal_audit = rows()
    for table in material:
        if table.startswith(("chat_", "dsh_chat_")) or table == "diagnosis_requests":
            assert terminal_rows[table] == material[table]
    assert all(event in terminal_rows["investigation_events"] for event in material["investigation_events"])

    with monkeypatch.context() as guarded:
        guard_io(guarded)
        new = env.incidents.reinvestigate(incident_id, session=env.session, idempotency_key="dsh-next-round")
        assert new == {"id": new["id"], "incident_id": incident_id, "sequence": 2, "status": "queued"}
        assert new["id"] != old
        after, audit = rows()
        assert audit == terminal_audit
        added = {}
        for table in terminal_rows:
            if table in {"investigations", "dsh_investigations", "investigation_principals", "investigation_events"}:
                assert all(row in after[table] for row in terminal_rows[table])
                added[table] = [row for row in after[table] if row not in terminal_rows[table]]
                assert len(added[table]) == 1
            else:
                assert after[table] == terminal_rows[table]
        round_row = added["investigations"][0]
        assert round_row["id"] == new["id"] and round_row["incident_id"] == incident_id
        assert round_row["sequence"] == 2 and round_row["cycle_id"] == 1 and round_row["status"] == "queued"
        link = added["dsh_investigations"][0]
        assert link["investigation_id"] == new["id"] and link["native_id"] != old_link["native_id"]
        assert link["start_policy"] == "explicit" and link["request_id"] is None and link["ingress_verified"] == 0
        assert link["profile_digest"] is None and link["execution"] == "not_started" and link["cursor"] is None
        for field in ("target_snapshot_json", "resource_snapshot_json", "binding_fingerprint"):
            assert link[field] == old_link[field]
        principal = added["investigation_principals"][0]
        assert principal["investigation_id"] == new["id"] and principal["user_id"] == env.session.actor.actor_id
        assert principal["principal_id"] == "user:" + new["id"] and principal["trigger_event_id"] is None
        event = added["investigation_events"][0]
        assert event["investigation_id"] == new["id"] and event["event_type"] == "investigation.lifecycle"
        assert event["idempotency_key"] == "reinvestigate:dsh-next-round"
        assert json.loads(event["payload_json"]) == {"from": None, "to": "queued", "reason": "reinvestigate"}
        for _ in range(2):
            baseline = rows()
            assert env.incidents.reinvestigate(
                incident_id, session=env.session, idempotency_key="dsh-next-round") == new
            with pytest.raises(IncidentError) as active:
                env.incidents.reinvestigate(incident_id, session=env.session, idempotency_key="new-other-key")
            assert active.value.code == "investigation_active"
            assert rows() == baseline
            waiting = env.core.analysis(env.session, new["id"], request_id="new-waiting")
            assert waiting["start_policy"] == "explicit" and waiting["execution"] == "not_started"
            assert waiting["allowed_actions"] == ["confirm_query"] and waiting["latest_submission"] is None
            assert waiting["cursor"] is None and waiting["resource_target"]["target_id"] == state.target_id
            assert not waiting["result_projected"]
            assert env.core.reconcile_due() == 0
            after_business, after_audit = rows()
            assert after_business == baseline[0]
            assert after_audit[:-1] == baseline[1] and len(after_audit) == len(baseline[1]) + 1
            authorized = after_audit[-1]
            assert authorized == {
                "id": baseline[1][-1]["id"] + 1, "actor_id": env.session.actor.actor_id,
                "target_type": "resource_read", "target_id": state.target_id,
                "action": "resource_read_authorize", "reason": "k8s.deployment_status.v1",
                "before_json": None, "after_json": json.dumps({
                    "authorizing_binding_ids": [state.role_id], "binding_fingerprint": link["binding_fingerprint"],
                    "command_ref": None, "query_type": "k8s.deployment_status.v1"}, ensure_ascii=False, sort_keys=True),
                "result": "authorized", "request_id": "new-waiting", "created_at": state.now[0]}
            assert read_committed_handoff(state.database, **env.request) == {**accepted, "idempotent": True}
            assert rows() == (after_business, after_audit)
        assert len(env.runtime.inputs) == 1 and query_count(state) == 2
        with state.database.connect() as conn:
            assert conn.execute("SELECT cycle_id FROM incidents WHERE id=?", (incident_id,)).fetchone()[0] == 1
            for table in ("dsh_investigation_inputs", "evidence_steps", "investigation_evidence_attempts"):
                assert conn.execute(f"SELECT count(*) FROM {table} WHERE investigation_id=?", (new["id"],)).fetchone()[0] == 0
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []




@pytest.mark.parametrize("failure,code", [("offline", "cluster_not_ready"), ("revoked", "not_found"),
    ("scope", "scope_changed"), ("runtime", "runtime_unavailable")])
def test_legacy_explicit_start_failure_does_not_fallback_or_dispatch(legacy, failure, code):
    env, state = legacy, legacy.state
    accepted = seed_committed_handoff(state.database, **env.request)
    with state.database.connect() as conn:
        if failure == "offline": conn.execute("UPDATE connector_enrollments SET active=0")
        elif failure == "revoked": conn.execute("UPDATE team_memberships SET active=0 WHERE id=?", (state.membership_id,))
        elif failure == "scope": conn.execute("UPDATE resource_bindings SET revision=revision+1 WHERE id=?", (state.binding_id,))
        else: env.runtime.available = False
    with pytest.raises(DshInvestigationError) as error:
        env.core.submit_input(env.session, accepted["investigation_id"], first_query(), request_id="denied")
    assert error.value.code == code
    assert env.runtime.inputs == [] and query_count(state) == 0
    assert counts(state)["diagnosis_requests"] == 0
    assert env.core.reconcile_due() == 0
