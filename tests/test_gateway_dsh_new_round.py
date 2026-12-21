"""Explicit, authenticated new rounds never inherit native inputs or uncertain work."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from apps.aiops_k8s_gateway.incident import IncidentError
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigationError
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from test_gateway_dsh_investigation_cutover import setup_evidence as setup
from dsh_investigation_fixtures import ingest, query_count, current_view


def complete(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    incident_id, inv = ingest(incidents, monkeypatch)
    session = state.session()
    core.reconcile_due()
    assert core.analysis(session, inv, request_id="terminal")["result_projected"]
    return state, incidents, core, runtime, incident_id, inv, session


def test_new_round_requires_live_authority_even_for_idempotent_replay(tmp_path, monkeypatch):
    import hashlib
    from contextlib import closing

    from aiops.contracts.dsh import canonical_json

    state, incidents, core, runtime, incident_id, old, session = complete(tmp_path, monkeypatch)
    admin = state.session("admin")

    def rows():
        with closing(state.database.connect()) as conn:
            return {table: [dict(row) for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                    for (table,) in conn.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")}

    def authorization(audit_id, request_id, fingerprint):
        return {"id": audit_id, "actor_id": session.actor.actor_id, "target_type": "resource_read",
                "target_id": state.target_id, "action": "resource_read_authorize",
                "reason": "k8s.deployment_status.v1", "before_json": None,
                "after_json": json.dumps({"authorizing_binding_ids": [state.role_id],
                    "binding_fingerprint": fingerprint, "command_ref": None,
                    "query_type": "k8s.deployment_status.v1"}, ensure_ascii=False, sort_keys=True),
                "result": "authorized", "request_id": request_id, "created_at": state.now[0]}

    def no_io(*_args, **_kwargs):
        pytest.fail("No implicit acquisition or Runtime call before explicit input / after denial")

    initial = rows()
    old_link = next(row for row in initial["dsh_investigations"] if row["investigation_id"] == old)
    target = json.loads(old_link["target_snapshot_json"])
    scope = {key: target[key] for key in ("cluster_id", "namespace", "workload_kind", "workload_name")}
    with monkeypatch.context() as quiet:
        for method in ("health", "view", "submit"):
            quiet.setattr(runtime, method, no_io)
        for method in ("read_deployment_status", "read_action_preflight"):
            quiet.setattr(state.reads, method, no_io)
        quiet.setattr(core, "admit_profile", no_io)
        quiet.setattr(core, "model_status", no_io)
        for fake in (None, "system:alert_automation", {"actor": state.users["alice"]}, admin):
            before = rows()
            with pytest.raises(IncidentError) as error:
                incidents.reinvestigate(incident_id, session=fake, idempotency_key="next")
            assert error.value.code in {"unauthorized", "not_found"}
            assert rows() == before
        before = rows()
        new = incidents.reinvestigate(incident_id, session=session, idempotency_key="next")
        assert new == {"id": new["id"], "incident_id": incident_id, "sequence": 2, "status": "queued"}
        created = rows()
        changed = {table for table in before if before[table] != created[table]}
        assert changed == {"investigations", "dsh_investigations", "investigation_principals", "investigation_events"}
        for table in changed:
            assert created[table][:-1] == before[table] and len(created[table]) == len(before[table]) + 1
        assert created["investigations"][-1] == {
            "id": new["id"], "incident_id": incident_id, "sequence": 2, "status": "queued",
            "created_at": state.now[0], "updated_at": state.now[0], "cycle_id": 1}
        link = created["dsh_investigations"][-1]
        assert link == {**old_link, "investigation_id": new["id"], "native_id": link["native_id"],
                       "request_id": None, "ingress_verified": 0, "profile_digest": None,
                       "execution": "not_started", "cursor": None, "error_code": None,
                       "reconcile_order": 0, "start_policy": "explicit", "created_at": state.now[0],
                       "target_snapshot_json": canonical_json(target).decode()}
        assert link["native_id"] != old_link["native_id"]
        principal = created["investigation_principals"][-1]
        assert principal == {**dict.fromkeys(principal), "investigation_id": new["id"],
                             "principal_id": "user:" + new["id"], "user_id": session.actor.actor_id}
        event = created["investigation_events"][-1]
        assert event["investigation_id"] == new["id"] and event["event_type"] == "investigation.lifecycle"
        assert event["idempotency_key"] == "reinvestigate:next"
        assert json.loads(event["payload_json"]) == {"from": None, "to": "queued", "reason": "reinvestigate"}
        assert not any(row["investigation_id"] == new["id"] for row in created["dsh_investigation_inputs"])
        assert incidents.reinvestigate(incident_id, session=session, idempotency_key="next") == new
        assert rows() == created
        with pytest.raises(ResourceReadError) as error:
            state.authorization.authorize_alert_read(old, request_id="old-principal")
        assert error.value.code == "scope_changed"
        assert rows() == created
        assert core.reconcile_due() == 0 and rows() == created
        waiting = core.analysis(session, new["id"], request_id="waiting")
        assert waiting["allowed_actions"] == ["confirm_query"]
        assert waiting["start_policy"] == "explicit" and waiting["execution"] == "not_started"
        assert waiting["latest_submission"] is None and not waiting["result_projected"]
        after = rows()
        assert after["admin_audit"] == created["admin_audit"] + [authorization(
            created["admin_audit"][-1]["id"] + 1, "waiting", link["binding_fingerprint"])]
        assert after["sqlite_sequence"] == [
            {**row, "seq": after["admin_audit"][-1]["id"]} if row["name"] == "admin_audit" else row
            for row in created["sqlite_sequence"]]
        assert all(after[table] == created[table] for table in created if table not in {"admin_audit", "sqlite_sequence"})
        assert len(runtime.inputs) == 1

    before_submit = rows()
    core.submit_input(session, new["id"], dict(action="confirm_query", content="新轮", idempotency_key="new-input", expected_cursor=None), request_id="start")
    submitted = rows()
    assert len(runtime.inputs) == 2

    def input_material(investigation_id, index, principal_ref):
        receipts = [row for row in submitted["dsh_investigation_inputs"] if row["investigation_id"] == investigation_id]
        assert len(receipts) == 1
        receipt = receipts[0]
        input_id = receipt["input_id"]
        facts = json.loads(receipt["fact_json"])
        assert len(facts) == 1 and runtime.inputs[index]["facts"] == facts
        assert json.loads(receipt["input_json"])["runtime_input"] == runtime.inputs[index]
        assert runtime.inputs[index]["operation_id"] == input_id
        assert receipt["action"] == ("start" if index == 0 else "confirm_query")
        assert runtime.inputs[index]["capacity_class"] == ("alert" if index == 0 else "interactive")
        assert receipt["session_hash"] == (None if index == 0 else hashlib.sha256(session.token.encode()).hexdigest())
        fact = facts[0]
        assert fact["deployment_target_id"] == state.target_id and fact["binding_fingerprint"] == link["binding_fingerprint"]
        assert fact["observed_at"] == "2026-10-26T00:00:00Z"
        assert json.loads(receipt["evidence_refs_json"]) == [
            {"step_id": "prefetch:" + input_id, "input_id": input_id, "fact_id": fact["fact_id"]}]
        steps = {row["id"]: row for row in submitted["evidence_steps"] if row["investigation_id"] == investigation_id}
        attempts = {row["attempt_id"]: row for row in submitted["investigation_evidence_attempts"]
                    if row["input_id"] == input_id}
        assert set(steps) == set(attempts) == {"prefetch:" + input_id, "preflight:" + input_id}
        command_ids = []
        for sequence, (prefix, purpose, revision, state_name) in enumerate((
            ("prefetch:", "读取精确绑定的 Deployment 状态", "k8s.deployment_status@1", "succeeded"),
            ("preflight:", "读取 Deployment 动作前置事实", "k8s.deployment_preflight@1", "failed"),
        ), 1):
            step, attempt = steps[prefix + input_id], attempts[prefix + input_id]
            assert (step["sequence"], step["purpose"], step["source"], step["state"]) == (sequence, purpose, "k8s", state_name)
            assert json.loads(step["scope_json"]) == scope
            assert step["attempt_started_at"] == step["attempt_finished_at"] == state.now[0]
            assert attempt["investigation_id"] == investigation_id and attempt["principal_ref"] == principal_ref
            assert json.loads(attempt["metadata_json"]) == {
                "attempt_id": prefix + input_id, "input_id": input_id, "principal_ref": principal_ref,
                "purpose": purpose, "tool_revision": revision, "scope": scope, "source": "k8s",
                "target_digest": hashlib.sha256(canonical_json(scope)).hexdigest(), "started_at": state.now[0]}
            command = next(row for row in submitted["connector_commands"] if row["id"] == attempt["command_or_call_ref"])
            assert (command["action"], command["cluster_id"], command["namespace"], command["status"], command["attempt_count"]) == (
                "get_resource", scope["cluster_id"], scope["namespace"], "succeeded", 1)
            assert json.loads(command["parameters_json"]) == {"resource_kind": "deployments", "name": scope["workload_name"], "output": "json"}
            command_ids.append(command["id"])
            if prefix == "prefetch:":
                assert receipt["command_ref"] == fact["command_ref"] == command["id"]
                assert attempt["fact_digest"] == hashlib.sha256(canonical_json(fact)).hexdigest()
                assert step["observed_at"] == state.now[0] and step["expires_at"] == state.now[0] + 300
                assert json.loads(step["result"]) == fact["data"]
                assert json.loads(step["evidence_references_json"]) == [fact["fact_id"]]
            else:
                assert attempt["fact_digest"] is None and command["id"] != fact["command_ref"]
                assert step["observed_at"] is step["expires_at"] is step["result"] is None
                assert json.loads(step["evidence_references_json"]) == []
                assert step["missing_guidance"] == "resource_read_failed"
        assert len(set(command_ids)) == 2
        assert not any(row["input_id"] == input_id for row in submitted["investigation_action_preflights"])
        return receipt, command_ids

    first, first_commands = input_material(old, 0, "alert:" + old)
    second, second_commands = input_material(new["id"], 1, "user:" + new["id"])
    assert first["input_id"] != second["input_id"]
    assert len(set(first_commands + second_commands)) == 4
    assert {row["id"] for row in submitted["connector_commands"]
            if json.loads(row["parameters_json"]).get("resource_kind") == "deployments"} == set(first_commands + second_commands)
    assert query_count(state) == len(first_commands + second_commands)
    assert runtime.inputs[1]["facts"][0]["fact_id"] != runtime.inputs[0]["facts"][0]["fact_id"]
    assert submitted["admin_audit"][:len(before_submit["admin_audit"])] == before_submit["admin_audit"]
    audits = submitted["admin_audit"][len(before_submit["admin_audit"]):]
    assert audits[0] == authorization(before_submit["admin_audit"][-1]["id"] + 1, "start", link["binding_fingerprint"])
    assert [(row["action"], row["result"]) for row in audits] == [
        ("resource_read_authorize", "authorized"), ("evidence_attempt", "running"),
        ("connector_command_queue", "success"), ("resource_read_queue", "queued"),
        ("evidence_attempt", "succeeded"), ("resource_read_deliver", "succeeded"),
        ("evidence_attempt", "running"), ("connector_command_queue", "success"),
        ("resource_read_queue", "queued"), ("evidence_attempt", "failed"),
        ("resource_read_denied", "resource_read_failed"), ("dsh_input_dispatch", "authorized")]
    for offset, row in enumerate(audits):
        assert row["id"] == audits[0]["id"] + offset and row["before_json"] is None
        if row["action"] == "connector_command_queue":
            assert type(row["created_at"]) is float and 0 < row["created_at"] < float("inf")
        else:
            assert row["created_at"] == state.now[0]
        if row["action"] == "evidence_attempt":
            prefix = "preflight:" if offset >= 6 else "prefetch:"
            terminal = row["result"] != "running"
            command = second_commands[1 if prefix == "preflight:" else 0] if terminal else None
            assert (row["actor_id"], row["target_type"], row["target_id"], row["request_id"]) == (
                None, "investigation", new["id"], prefix + second["input_id"])
            assert row["reason"] == ("resource_read_failed" if row["result"] == "failed" else row["result"])
            assert json.loads(row["after_json"]) == {"attempt_id": prefix + second["input_id"],
                "command_or_call_ref": command, "input_id": second["input_id"],
                "principal_ref": "user:" + new["id"], "state": row["result"]}
        elif row["action"] == "connector_command_queue":
            assert (row["actor_id"], row["target_type"], row["target_id"], row["reason"], row["request_id"]) == (
                session.actor.actor_id, "connector_commands", second_commands[1 if offset >= 6 else 0],
                "k8s.deployment_status.v1", second["input_id"])
            assert json.loads(row["after_json"]) == {"action": "get_resource", "cluster_id": scope["cluster_id"], "namespace": scope["namespace"]}
        elif row["action"].startswith("resource_read_") and offset:
            command = second_commands[1 if offset >= 6 else 0]
            expected = authorization(row["id"], second["input_id"], link["binding_fingerprint"])
            after_json = {"command_ref": command, "query_type": "k8s.deployment_status.v1"}
            if row["action"] != "resource_read_denied":
                after_json.update(authorizing_binding_ids=[state.role_id], binding_fingerprint=link["binding_fingerprint"])
            assert row == {**expected, "action": row["action"], "result": row["result"],
                           "after_json": json.dumps(after_json, ensure_ascii=False, sort_keys=True)}
        elif row["action"] == "dsh_input_dispatch":
            assert row == {"id": row["id"], "actor_id": session.actor.actor_id,
                "target_type": "investigation_analysis", "target_id": new["id"], "action": "dsh_input_dispatch",
                "reason": "confirm_query", "before_json": None, "after_json": json.dumps({
                    "input_id": second["input_id"], "model_revision": runtime.revision,
                    "profile_digest": runtime.digest}, ensure_ascii=False, sort_keys=True),
                "result": "authorized", "request_id": "start", "created_at": state.now[0]}
    assert core.analysis(session, new["id"], request_id="done")["result_projected"]
    terminal = rows()
    assert terminal["admin_audit"] == submitted["admin_audit"] + [authorization(
        submitted["admin_audit"][-1]["id"] + 1, "done", link["binding_fingerprint"])]
    for table in ("connector_commands", "evidence_steps", "investigation_evidence_attempts", "investigation_action_preflights"):
        assert terminal[table] == submitted[table]
    for table in ("incidents", "diagnosis_requests", "investigation_principals", "alert_source_proofs", "alert_source_events"):
        assert terminal[table] == created[table]
    for table in ("dsh_investigations", "dsh_investigation_inputs", "investigation_events"):
        assert [row for row in terminal[table] if row["investigation_id"] == old] == [
            row for row in initial[table] if row["investigation_id"] == old]
    assert len(runtime.inputs) == 2
    state.sessions.revoke(session.token)
    revoked = rows()
    assert revoked == {**terminal, "sessions": [row for row in terminal["sessions"]
                                               if row["token_hash"] != hashlib.sha256(session.token.encode()).hexdigest()]}
    with monkeypatch.context() as quiet:
        for method in ("health", "view", "submit"):
            quiet.setattr(runtime, method, no_io)
        for method in ("read_deployment_status", "read_action_preflight"):
            quiet.setattr(state.reads, method, no_io)
        with pytest.raises(IncidentError) as error:
            incidents.reinvestigate(incident_id, session=session, idempotency_key="next")
        assert error.value.code == "unauthorized"
    assert rows() == revoked and len(runtime.inputs) == 2
    with closing(state.database.connect()) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_unknown_historical_cycle_repeatedly_refuses_without_new_state(tmp_path, monkeypatch):
    from contextlib import closing, contextmanager

    from apps.aiops_k8s_gateway import gateway_db
    from apps.aiops_k8s_gateway.incident_cycles import read_cycle_in

    gateway_db._register_source_dependencies()
    registry, fk_registry = gateway_db._MIGRATIONS, gateway_db._MIGRATION_FK_OFF
    migrations, fk_flags = dict(registry), dict(fk_registry)
    register = gateway_db.register_migrations

    @contextmanager
    def before_cycles():
        def historical_registration(items, *, fk_off=False):
            for version, sql in items:
                if version not in migrations or sql != migrations[version] or fk_off != fk_flags.get(version, False):
                    raise RuntimeError(f"Conflicting historical migration {version}")
                if version <= 87:
                    register(((version, sql),), fk_off=fk_off)

        with monkeypatch.context() as patch:
            try:
                registry.clear()
                registry.update({v: sql for v, sql in migrations.items() if v <= 87})
                fk_registry.clear()
                fk_registry.update({v: flag for v, flag in fk_flags.items() if v <= 87})
                patch.setattr(gateway_db, "register_migrations", historical_registration)
                yield
            finally:
                patch.undo()
                registry.clear()
                registry.update(migrations)
                fk_registry.clear()
                fk_registry.update(fk_flags)
                assert gateway_db._MIGRATIONS is registry and registry == migrations
                assert gateway_db._MIGRATION_FK_OFF is fk_registry and fk_registry == fk_flags
                assert gateway_db.register_migrations is register

    with before_cycles():
        state, incidents, core, runtime = setup(tmp_path)
        with closing(state.database.connect()) as conn, conn:
            assert {row[0] for row in conn.execute("SELECT version FROM schema_migrations")} == {v for v in migrations if v <= 87}
            target = state.catalog.read_target_in(conn, state.target_id)
            saved = {
                "incidents": {"id": "history-incident", "title": "History", "severity": "medium", "status": "active",
                    "created_at": 1000.0, "updated_at": 1000.0, "cluster_id": target["cluster_id"],
                    "namespace": target["namespace"], "alertname": "History", "binding_status": "bound",
                    "correlation_key": "saved-history", "deployment_target_id": state.target_id,
                    "resource_binding_id": target["binding_id"], "binding_revision": target["binding_revision"],
                    "service_id": target["service_id"], "team_id": target["team_id"],
                    "workload_kind": target["workload_kind"], "workload_name": target["workload_name"],
                    "revision": 1, "lifecycle_state": "firing", "resolved_at": None, "reopened_at": None,
                    "evidence_revision": 0, "origin": "alert"},
                "investigations": {"id": "history-investigation", "incident_id": "history-incident", "sequence": 1,
                    "status": "terminated", "created_at": 1000.0, "updated_at": 1000.0},
                "diagnosis_requests": {"id": "history-request", "investigation_id": "history-investigation",
                    "status": "cancelled", "attempt_count": 0, "next_attempt_at": 1000.0, "deadline_at": 1900.0,
                    "last_error": None, "result_hash": None, "result_json": None, "outcome": None,
                    "created_at": 1000.0, "updated_at": 1000.0, "accepted_at": None, "routing_version": "legacy_v1"},
            }
            for table, row in saved.items():
                assert set(row) == {column[1] for column in conn.execute(f'PRAGMA table_info("{table}")')}
                conn.execute(f'INSERT INTO "{table}" ({",".join(row)}) VALUES ({",".join("?" for _ in row)})', tuple(row.values()))
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    history = saved["incidents"]["id"]
    session = state.session()  # The real current runner upgrades the saved history.

    def rows():
        with closing(state.database.connect()) as conn:
            assert read_cycle_in(conn, history) is None
            assert conn.execute("SELECT cycle_id FROM investigations WHERE id='history-investigation'").fetchone()[0] is None
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            return {table: [dict(row) for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                    for (table,) in conn.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")}

    before = rows()
    # Migration99 retires this safe terminal request leaf; its governance parents remain.
    assert before["diagnosis_requests"] == []
    for table in ("incidents", "investigations"):
        expected = saved[table]
        assert {key: before[table][0][key] for key in expected} == expected
    assert before["dsh_investigations"] == before["dsh_investigation_inputs"] == before["investigation_principals"] == []
    with closing(state.database.connect()) as conn:
        assert {row[0] for row in conn.execute("SELECT version FROM schema_migrations")} == set(migrations)
        scope = state.authorization.authorize_user_read_in(conn, session, state.target_id, now=state.now[0])
        assert scope.deployment_target_id == state.target_id and state.catalog.read_target_in(conn, state.target_id) == target
    with monkeypatch.context() as quiet:
        for adapter, methods in ((runtime, ("health", "view", "submit")),
                                 (state.reads, ("read_deployment_status", "read_action_preflight"))):
            for method in methods:
                quiet.setattr(adapter, method, lambda *_args, **_kwargs: pytest.fail("Unknown cycle cannot cause I/O"))
        for key in ("history", "history", "another-key"):
            with pytest.raises(IncidentError) as denied:
                incidents.reinvestigate(history, session=session, idempotency_key=key)
            assert denied.value.code == "scope_changed"
            assert str(denied.value) == "New Investigation requires a known Incident cycle"
            assert rows() == before
    assert query_count(state) == len(runtime.inputs) == 0

    # The same real owners/session remain usable for a verified Source cycle.
    known, old_known = ingest(incidents, monkeypatch)
    assert core.reconcile_due() == 1
    assert core.analysis(session, old_known, request_id="known-terminal")["result_projected"]
    first_material = _assert_single_input_acquisitions(state, runtime, old_known)
    new = incidents.reinvestigate(known, session=session, idempotency_key="known-next")
    assert new["sequence"] == 2 and new["status"] == "queued"
    with closing(state.database.connect()) as conn:
        assert read_cycle_in(conn, known) == 1
        assert conn.execute("SELECT cycle_id FROM investigations WHERE id=?", (new["id"],)).fetchone()[0] == 1
        assert conn.execute("SELECT user_id FROM investigation_principals WHERE investigation_id=?", (new["id"],)).fetchone()[0] == session.actor.actor_id
        new_link = dict(conn.execute("SELECT * FROM dsh_investigations WHERE investigation_id=?", (new["id"],)).fetchone())
        assert new_link["native_id"] != first_material["dsh_investigations"][0]["native_id"]
        assert new_link["start_policy"] == "explicit" and new_link["request_id"] is new_link["profile_digest"] is None
        assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs WHERE investigation_id=?", (new["id"],)).fetchone()[0] == 0
    assert core.reconcile_due() == 0 and len(runtime.inputs) == 1 and query_count(state) == 2
    core.submit_input(session, new["id"], dict(action="confirm_query", content="新轮", idempotency_key="known-input",
                                             expected_cursor=None), request_id="known-start")
    assert len(runtime.inputs) == 2 and core.analysis(session, new["id"], request_id="known-result")["result_projected"]
    after = rows()
    receipt, = [row for row in after["dsh_investigation_inputs"] if row["investigation_id"] == new["id"]]
    fact, = json.loads(receipt["fact_json"])
    assert runtime.inputs[1]["operation_id"] == receipt["input_id"] and runtime.inputs[1]["facts"] == [fact]
    assert json.loads(receipt["input_json"])["runtime_input"] == runtime.inputs[1]
    assert json.loads(receipt["evidence_refs_json"]) == [
        {"input_id": receipt["input_id"], "step_id": "prefetch:" + receipt["input_id"], "fact_id": fact["fact_id"]}]
    assert fact["fact_id"] != runtime.inputs[0]["facts"][0]["fact_id"]
    assert fact["deployment_target_id"] == state.target_id and fact["binding_fingerprint"] == new_link["binding_fingerprint"]
    attempts = {row["attempt_id"]: row for row in after["investigation_evidence_attempts"] if row["input_id"] == receipt["input_id"]}
    steps = {row["id"]: row for row in after["evidence_steps"] if row["investigation_id"] == new["id"]}
    assert set(attempts) == set(steps) == {"prefetch:" + receipt["input_id"], "preflight:" + receipt["input_id"]}
    commands = set()
    for prefix, purpose, revision, terminal in (
        ("prefetch:", "读取精确绑定的 Deployment 状态", "k8s.deployment_status@1", "succeeded"),
        ("preflight:", "读取 Deployment 动作前置事实", "k8s.deployment_preflight@1", "failed"),
    ):
        step, attempt = steps[prefix + receipt["input_id"]], attempts[prefix + receipt["input_id"]]
        assert (step["purpose"], step["state"], step["source"]) == (purpose, terminal, "k8s")
        assert json.loads(step["scope_json"]) == scope.identity
        assert step["attempt_started_at"] == step["attempt_finished_at"] == state.now[0]
        metadata = json.loads(attempt["metadata_json"])
        assert metadata["purpose"] == purpose and metadata["tool_revision"] == revision and metadata["scope"] == scope.identity
        assert attempt["principal_ref"] == "user:" + new["id"] and attempt["investigation_id"] == new["id"]
        command = next(row for row in after["connector_commands"] if row["id"] == attempt["command_or_call_ref"])
        assert (command["action"], command["status"], command["cluster_id"], command["namespace"]) == ("get_resource", "succeeded", target["cluster_id"], target["namespace"])
        assert json.loads(command["parameters_json"]) == {"resource_kind": "deployments", "name": target["workload_name"], "output": "json"}
        commands.add(command["id"])
        if prefix == "prefetch:":
            assert command["id"] == receipt["command_ref"] == fact["command_ref"]
            assert json.loads(step["evidence_references_json"]) == [fact["fact_id"]] and json.loads(step["result"]) == fact["data"]
            assert step["observed_at"] == state.now[0] and step["expires_at"] == state.now[0] + 300
        else:
            assert step["observed_at"] is step["expires_at"] is step["result"] is None
            assert json.loads(step["evidence_references_json"]) == [] and step["missing_guidance"] == "resource_read_failed"
    first_commands = {row["command_or_call_ref"] for row in first_material["investigation_evidence_attempts"]}
    assert len(commands) == 2 and commands.isdisjoint(first_commands) and query_count(state) == len(commands | first_commands)
    assert after["investigation_action_preflights"] == []
    for table in ("incidents", "investigations"):
        expected = saved[table]
        assert {key: after[table][0][key] for key in expected} == expected
    assert not any(row["id"] == saved["diagnosis_requests"]["id"] for row in after["diagnosis_requests"])
    assert gateway_db._MIGRATIONS is registry and registry == migrations
    assert gateway_db._MIGRATION_FK_OFF is fk_registry and fk_registry == fk_flags
    assert gateway_db.register_migrations is register


def test_two_creators_cannot_create_two_active_rounds(tmp_path, monkeypatch):
    state, incidents, _, _, incident_id, _, session = complete(tmp_path, monkeypatch)

    def create(key):
        try:
            return incidents.reinvestigate(incident_id, session=session, idempotency_key=key)
        except IncidentError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, ("one", "two")))
    assert sum(isinstance(result, dict) for result in results) == 1
    assert "investigation_active" in results
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM investigations WHERE status IN ('queued','running','paused','human_led')").fetchone()[0] == 1


def _assert_single_input_acquisitions(state, runtime, investigation_id):
    import hashlib
    from contextlib import closing

    from aiops.contracts.dsh import canonical_json

    with closing(state.database.connect()) as conn:
        material = {table: [dict(row) for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                    for (table,) in conn.execute(
                        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert len(runtime.inputs) == len(material["dsh_investigation_inputs"]) == 1
    receipt = material["dsh_investigation_inputs"][0]
    assert receipt["investigation_id"] == investigation_id and receipt["capacity_class"] == "alert"
    input_id = receipt["input_id"]
    fact, = json.loads(receipt["fact_json"])
    assert runtime.inputs[0]["operation_id"] == input_id and runtime.inputs[0]["facts"] == [fact]
    assert json.loads(receipt["input_json"])["runtime_input"] == runtime.inputs[0]
    link = next(row for row in material["dsh_investigations"] if row["investigation_id"] == investigation_id)
    target = json.loads(link["target_snapshot_json"])
    scope = {key: target[key] for key in ("cluster_id", "namespace", "workload_kind", "workload_name")}
    assert fact["deployment_target_id"] == state.target_id and fact["binding_fingerprint"] == link["binding_fingerprint"]
    assert fact["observed_at"] == "2026-10-26T00:00:00Z"
    assert json.loads(receipt["evidence_refs_json"]) == [
        {"input_id": input_id, "step_id": "prefetch:" + input_id, "fact_id": fact["fact_id"]}]
    steps = {row["id"]: row for row in material["evidence_steps"]}
    attempts = {row["attempt_id"]: row for row in material["investigation_evidence_attempts"]}
    assert set(steps) == set(attempts) == {"prefetch:" + input_id, "preflight:" + input_id}
    command_ids = []
    for sequence, (prefix, purpose, revision, state_name) in enumerate((
        ("prefetch:", "读取精确绑定的 Deployment 状态", "k8s.deployment_status@1", "succeeded"),
        ("preflight:", "读取 Deployment 动作前置事实", "k8s.deployment_preflight@1", "failed"),
    ), 1):
        step, attempt = steps[prefix + input_id], attempts[prefix + input_id]
        assert step["investigation_id"] == attempt["investigation_id"] == investigation_id
        assert (step["sequence"], step["purpose"], step["source"], step["state"]) == (sequence, purpose, "k8s", state_name)
        assert json.loads(step["scope_json"]) == scope
        assert step["attempt_started_at"] == step["attempt_finished_at"] == state.now[0]
        assert attempt["input_id"] == input_id and attempt["principal_ref"] == "alert:" + investigation_id
        assert json.loads(attempt["metadata_json"]) == {
            "attempt_id": prefix + input_id, "input_id": input_id, "principal_ref": "alert:" + investigation_id,
            "purpose": purpose, "tool_revision": revision, "scope": scope, "source": "k8s",
            "target_digest": hashlib.sha256(canonical_json(scope)).hexdigest(), "started_at": state.now[0]}
        command = next(row for row in material["connector_commands"] if row["id"] == attempt["command_or_call_ref"])
        assert (command["action"], command["cluster_id"], command["namespace"], command["status"], command["attempt_count"]) == (
            "get_resource", scope["cluster_id"], scope["namespace"], "succeeded", 1)
        assert json.loads(command["parameters_json"]) == {"resource_kind": "deployments", "name": scope["workload_name"], "output": "json"}
        command_ids.append(command["id"])
        if prefix == "prefetch:":
            assert receipt["command_ref"] == fact["command_ref"] == command["id"]
            assert attempt["fact_digest"] == hashlib.sha256(canonical_json(fact)).hexdigest()
            assert json.loads(step["result"]) == fact["data"]
            assert json.loads(step["evidence_references_json"]) == [fact["fact_id"]]
            assert step["observed_at"] == state.now[0] and step["expires_at"] == state.now[0] + 300
        else:
            assert command["id"] != fact["command_ref"] and attempt["fact_digest"] is None
            assert step["observed_at"] is step["expires_at"] is step["result"] is None
            assert json.loads(step["evidence_references_json"]) == [] and step["missing_guidance"] == "resource_read_failed"
    assert len(set(command_ids)) == 2 and material["investigation_action_preflights"] == []
    assert {row["id"] for row in material["connector_commands"]
            if json.loads(row["parameters_json"]).get("resource_kind") == "deployments"} == set(command_ids)
    assert query_count(state) == len(command_ids)
    return material


@pytest.mark.parametrize("status", ["failed", "terminated"])
def test_failed_label_or_new_native_does_not_clear_unknown_input(tmp_path, monkeypatch, status):
    state, incidents, core, runtime = setup(tmp_path)
    incident_id, inv = ingest(incidents, monkeypatch)
    session = state.session()
    runtime.lose_receipt = True
    core.reconcile_due()
    current_view(runtime)["input_operation_id"] = "unrelated-operation"
    with state.database.connect() as conn:
        conn.execute("UPDATE investigations SET status=?", (status,))
    before = _assert_single_input_acquisitions(state, runtime, inv)
    with monkeypatch.context() as quiet:
        for adapter, methods in ((runtime, ("health", "view", "submit")),
                                 (state.reads, ("read_deployment_status", "read_action_preflight"))):
            for method in methods:
                quiet.setattr(adapter, method, lambda *_args, **_kwargs: pytest.fail("Uncertain input cannot cause I/O"))
        with pytest.raises(IncidentError) as error:
            incidents.reinvestigate(incident_id, session=session, idempotency_key="cannot-bypass")
        assert error.value.code == "diagnosis_outcome_unknown"
        assert _assert_single_input_acquisitions(state, runtime, inv) == before
        with pytest.raises(DshInvestigationError) as error:
            core.submit_input(session, inv, dict(action="confirm_query", content="retry", idempotency_key="retry", expected_cursor=None), request_id="retry")
        assert error.value.code == "input_in_progress"
    after = _assert_single_input_acquisitions(state, runtime, inv)
    expected_audit = {"id": before["admin_audit"][-1]["id"] + 1, "actor_id": session.actor.actor_id,
        "target_type": "resource_read", "target_id": state.target_id, "action": "resource_read_authorize",
        "reason": "k8s.deployment_status.v1", "before_json": None, "after_json": json.dumps({
            "authorizing_binding_ids": [state.role_id], "binding_fingerprint": runtime.inputs[0]["facts"][0]["binding_fingerprint"],
            "command_ref": None, "query_type": "k8s.deployment_status.v1"}, ensure_ascii=False, sort_keys=True),
        "result": "authorized", "request_id": "retry", "created_at": state.now[0]}
    assert after == {**before, "admin_audit": before["admin_audit"] + [expected_audit]}


def test_earlier_uncertain_input_blocks_later_round_and_input(tmp_path, monkeypatch):
    state, incidents, core, runtime, incident_id, old, session = complete(tmp_path, monkeypatch)
    new = incidents.reinvestigate(incident_id, session=session, idempotency_key="new")
    with state.database.connect() as conn:
        conn.execute("UPDATE dsh_investigation_inputs SET admission='uncertain' WHERE investigation_id=?", (old,))
        conn.execute("UPDATE investigations SET status='failed' WHERE id=?", (new["id"],))
    before = _assert_single_input_acquisitions(state, runtime, old)
    with monkeypatch.context() as quiet:
        for adapter, methods in ((runtime, ("health", "view", "submit")),
                                 (state.reads, ("read_deployment_status", "read_action_preflight"))):
            for method in methods:
                quiet.setattr(adapter, method, lambda *_args, **_kwargs: pytest.fail("Earlier uncertain input cannot cause I/O"))
        with pytest.raises(IncidentError) as error:
            incidents.reinvestigate(incident_id, session=session, idempotency_key="third")
        assert error.value.code == "diagnosis_outcome_unknown"
        assert _assert_single_input_acquisitions(state, runtime, old) == before
        with pytest.raises(DshInvestigationError) as error:
            core.submit_input(session, new["id"], dict(action="confirm_query", content="retry", idempotency_key="retry", expected_cursor=None), request_id="retry")
        assert error.value.code == "input_in_progress"
    after = _assert_single_input_acquisitions(state, runtime, old)
    expected_audit = {"id": before["admin_audit"][-1]["id"] + 1, "actor_id": session.actor.actor_id,
        "target_type": "resource_read", "target_id": state.target_id, "action": "resource_read_authorize",
        "reason": "k8s.deployment_status.v1", "before_json": None, "after_json": json.dumps({
            "authorizing_binding_ids": [state.role_id], "binding_fingerprint": runtime.inputs[0]["facts"][0]["binding_fingerprint"],
            "command_ref": None, "query_type": "k8s.deployment_status.v1"}, ensure_ascii=False, sort_keys=True),
        "result": "authorized", "request_id": "retry", "created_at": state.now[0]}
    assert after == {**before, "admin_audit": before["admin_audit"] + [expected_audit]}


@pytest.mark.parametrize("change", ["session", "role", "cycle"])
def test_new_round_withholds_result_after_authority_or_cycle_changes(tmp_path, monkeypatch, change):
    state, incidents, core, runtime, incident_id, _, session = complete(tmp_path, monkeypatch)
    new = incidents.reinvestigate(incident_id, session=session, idempotency_key="new")
    core.submit_input(session, new["id"], dict(action="confirm_query", content="新轮", idempotency_key="input", expected_cursor=None), request_id="start")
    if change == "session":
        state.sessions.revoke(session.token)
    else:
        with state.database.connect() as conn:
            if change == "role":
                conn.execute("UPDATE role_bindings SET active=0 WHERE id=?", (state.role_id,))
            else:
                conn.execute("UPDATE incidents SET cycle_id=cycle_id+1 WHERE id=?", (incident_id,))
    core.reconcile_due()
    with state.database.connect() as conn:
        row = conn.execute("SELECT projected,terminal_record_json FROM dsh_investigation_inputs WHERE investigation_id=?", (new["id"],)).fetchone()
        assert row["projected"] == 0 and json.loads(row["terminal_record_json"])["native_id"] in runtime.views
        assert conn.execute("SELECT count(*) FROM investigation_judgments WHERE investigation_id=?", (new["id"],)).fetchone()[0] == 0


@pytest.mark.parametrize("fail_first", [False, True])
def test_migration_keeps_historical_cycles_unknown_and_new_incidents_start_at_one(tmp_path, monkeypatch, fail_first):
    from contextlib import closing, contextmanager

    from apps.aiops_k8s_gateway import gateway_db
    from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
    from apps.aiops_k8s_gateway.incident import AlertSignal, IncidentService
    from apps.aiops_k8s_gateway.incident_cycles import read_cycle_in
    from dsh_gateway_fixtures import gateway_state

    # Preload the retained declarations before freezing either registry object.
    gateway_db._register_source_dependencies()
    registry = gateway_db._MIGRATIONS
    fk_registry = gateway_db._MIGRATION_FK_OFF
    migrations = dict(registry)
    fk_flags = dict(fk_registry)
    register = gateway_db.register_migrations
    assert 87 in migrations and 88 in migrations
    database = gateway_db.GatewayDatabase(tmp_path / "gateway.db")

    @contextmanager
    def at_version(cut):
        def historical_registration(items, *, fk_off=False):
            for version, sql in items:
                if (version not in migrations or sql != migrations[version]
                        or fk_off != fk_flags.get(version, False)):
                    raise RuntimeError(f"Conflicting historical migration {version}")
                if version <= cut:
                    # The original registrar still checks duplicate SQL/flags.
                    register(((version, sql),), fk_off=fk_off)

        with monkeypatch.context() as patch:
            try:
                registry.clear()
                registry.update({v: sql for v, sql in migrations.items() if v <= cut})
                fk_registry.clear()
                fk_registry.update({v: flag for v, flag in fk_flags.items() if v <= cut})
                patch.setattr(gateway_db, "register_migrations", historical_registration)
                yield
            finally:
                patch.undo()
                registry.clear()
                registry.update(migrations)
                fk_registry.clear()
                fk_registry.update(fk_flags)
                assert gateway_db._MIGRATIONS is registry and registry == migrations
                assert gateway_db._MIGRATION_FK_OFF is fk_registry and fk_registry == fk_flags
                assert gateway_db.register_migrations is register

    # Fixed saved rows, not a current ingress call or a reconstruction algorithm.
    saved = {
        "incidents": {
            "id": "history-incident", "title": "Historical", "severity": "medium", "status": "active",
            "created_at": 1000.0, "updated_at": 1000.0, "cluster_id": None, "namespace": None,
            "alertname": "Historical", "binding_status": "unbound", "correlation_key": "saved-history",
            "deployment_target_id": None, "resource_binding_id": None, "binding_revision": None,
            "service_id": None, "team_id": None, "workload_kind": None, "workload_name": None,
            "revision": 1, "lifecycle_state": "firing", "resolved_at": None, "reopened_at": None,
            "evidence_revision": 0, "origin": "alert",
        },
        "investigations": {
            "id": "history-investigation", "incident_id": "history-incident", "sequence": 1,
            "status": "queued", "created_at": 1000.0, "updated_at": 1000.0,
        },
        "diagnosis_requests": {
            "id": "history-request", "investigation_id": "history-investigation", "status": "pending",
            "attempt_count": 0, "next_attempt_at": 1000.0, "deadline_at": 1900.0, "last_error": None,
            "result_hash": None, "result_json": None, "outcome": None, "created_at": 1000.0,
            "updated_at": 1000.0, "accepted_at": None, "routing_version": "dsh_alert_v1",
        },
        "dsh_investigations": {
            "investigation_id": "history-investigation", "request_id": "history-request",
            "native_id": "saved-history-native", "ingress_verified": 0, "target_snapshot_json": None,
            "binding_fingerprint": None, "profile_digest": None, "execution": "not_started",
            "cursor": None, "error_code": None, "created_at": 1000.0, "reconcile_order": 0,
            "start_policy": "automatic_alert",
        },
    }
    old = saved["incidents"]["id"]
    old_investigation = saved["investigations"]["id"]

    def snapshot(conn):
        schema = [tuple(row) for row in conn.execute(
            "SELECT type,name,tbl_name,rootpage,sql FROM sqlite_schema ORDER BY type,name")]
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")]
        return {
            "schema": schema,
            "columns": {table: [tuple(row) for row in conn.execute(f'PRAGMA table_info("{table}")')]
                        for table in tables},
            "rows": {table: [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                     for table in tables},
            "foreign_keys": [tuple(row) for row in conn.execute("PRAGMA foreign_key_check")],
        }

    def retained(conn):
        for table, expected in saved.items():
            key = "investigation_id" if table == "dsh_investigations" else "id"
            row = dict(conn.execute(f'SELECT * FROM "{table}" WHERE {key}=?', (expected[key],)).fetchone())
            assert {column: row[column] for column in expected} == expected
        assert read_cycle_in(conn, old) is None
        assert conn.execute("SELECT cycle_id FROM investigations WHERE id=?", (old_investigation,)).fetchone()[0] is None
        assert conn.execute("SELECT resource_snapshot_json FROM dsh_investigations WHERE investigation_id=?",
                            (old_investigation,)).fetchone()[0] is None
        assert conn.execute("SELECT count(*) FROM investigation_principals").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=88").fetchone()[0] == 1

    with at_version(87):
        with closing(database.connect()) as conn, conn:
            assert [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")] == sorted(
                version for version in migrations if version <= 87)
            for table, row in saved.items():
                assert set(row) == {column[1] for column in conn.execute(f'PRAGMA table_info("{table}")')}
                conn.execute(f'INSERT INTO "{table}" ({",".join(row)}) VALUES ({",".join("?" for _ in row)})',
                             tuple(row.values()))
            assert "cycle_id" not in {row[1] for row in conn.execute("PRAGMA table_info(incidents)")}
            assert "cycle_id" not in {row[1] for row in conn.execute("PRAGMA table_info(investigations)")}
            assert "resource_snapshot_json" not in {row[1] for row in conn.execute("PRAGMA table_info(dsh_investigations)")}
            assert conn.execute("SELECT name FROM sqlite_schema WHERE name='investigation_principals'").fetchall() == []
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        with closing(sqlite3.connect(database.db_path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("PRAGMA query_only=ON")
            before = snapshot(conn)

    with at_version(88):
        if fail_first:
            with monkeypatch.context() as broken:
                broken.setitem(registry, 88, migrations[88] + "\nINVALID MIGRATION;")
                with pytest.raises(sqlite3.OperationalError, match='near "INVALID": syntax error') as error:
                    database.connect()
                assert error.value.sqlite_errorcode == sqlite3.SQLITE_ERROR
            # No Gateway connect here: inspect the failed migration read-only.
            with closing(sqlite3.connect(database.db_path.as_uri() + "?mode=ro", uri=True)) as conn:
                conn.execute("PRAGMA query_only=ON")
                assert snapshot(conn) == before
        for _ in range(2):  # Real retry/upgrade, then reopen without a second application.
            with closing(database.connect()) as conn:
                assert [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")] == sorted(
                    version for version in migrations if version <= 88)
                retained(conn)
                assert "session_hash" in {row[1] for row in conn.execute("PRAGMA table_info(dsh_investigation_inputs)")}
                assert "terminal_record_json" in {row[1] for row in conn.execute("PRAGMA table_info(dsh_investigation_inputs)")}

    for _ in range(2):  # Restore the original complete registry; use its real runner.
        with closing(database.connect()) as conn:
            assert [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")] == sorted(migrations)
            retained(conn)

    # Compatibility ingress proves initialization only, not Source authorization.
    state = gateway_state(tmp_path)
    incidents = IncidentService(database, state.catalog, ConnectorIdentity(database), clock=lambda: state.now[0])
    new = incidents.ingest(AlertSignal("new", "NewCase", "firing", "medium", "cluster-test", "unbound"))["incident"]["id"]
    with closing(database.connect()) as conn:
        retained(conn)
        assert read_cycle_in(conn, new) == 1
        assert [tuple(row) for row in conn.execute(
            "SELECT sequence,cycle_id FROM investigations WHERE incident_id=? ORDER BY sequence", (new,))] == [(1, 1)]
        assert conn.execute("SELECT binding_status FROM incidents WHERE id=?", (new,)).fetchone()[0] == "unbound"
    assert gateway_db._MIGRATIONS is registry and registry == migrations
    assert gateway_db._MIGRATION_FK_OFF is fk_registry and fk_registry == fk_flags
    assert gateway_db.register_migrations is register


@pytest.mark.parametrize("guard", ["csrf", "none"])
def test_http_adapter_passes_current_session_and_keeps_existing_guards(tmp_path, monkeypatch, guard):
    from types import SimpleNamespace
    from apps.aiops_k8s_gateway.investigation_event_http import dispatch_post
    from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents

    state, incidents, _, runtime, incident_id, old, session = complete(tmp_path, monkeypatch)
    responses = []
    handler = SimpleNamespace(read_json_body=lambda: {"idempotency_key": "http-next"},
                              write_json=lambda status, body: responses.append((int(status), body)))
    before = _assert_single_input_acquisitions(state, runtime, old)
    with monkeypatch.context() as quiet:
        for adapter, methods in ((runtime, ("health", "view", "submit")),
                                 (state.reads, ("read_deployment_status", "read_action_preflight"))):
            for method in methods:
                quiet.setattr(adapter, method, lambda *_args, **_kwargs: pytest.fail("HTTP new round cannot cause I/O"))
        assert dispatch_post(handler, f"/api/v1/incidents/{incident_id}/reinvestigate", state.sessions.actor_view,
            incidents, InvestigationEvents(state.database), lambda _: (session, None), lambda *_: guard != "csrf",
            lambda _: "http", lambda code, message, request: {"code": code, "message": message})
    after = _assert_single_input_acquisitions(state, runtime, old)
    if guard == "none":
        assert len(responses) == 1 and responses[0][0] == 200
        new = responses[0][1]["investigation"]
        assert new == {"id": new["id"], "incident_id": incident_id, "sequence": 2, "status": "queued"}
        assert len(after["investigations"]) == 2
        changed = {table for table in before if before[table] != after[table]}
        assert changed == {"investigations", "dsh_investigations", "investigation_principals", "investigation_events"}
        for table in changed:
            assert after[table][:-1] == before[table] and len(after[table]) == len(before[table]) + 1
        assert after["investigation_principals"][-1]["user_id"] == session.actor.actor_id
        new_link = after["dsh_investigations"][-1]
        assert new_link["investigation_id"] == new["id"] and new_link["start_policy"] == "explicit"
        assert new_link["request_id"] is new_link["profile_digest"] is None
        assert new_link["native_id"] != before["dsh_investigations"][0]["native_id"]
    else:
        assert responses == [(403, {"code": "csrf_required", "message": "missing or invalid CSRF token"})]
        assert len(after["investigations"]) == 1 and after == before
