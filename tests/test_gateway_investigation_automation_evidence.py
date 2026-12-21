"""Automation Evidence seams; real published Gate, controlled I/O and SQLite."""
import pytest
from test_gateway_investigation_action_gate import gate_workflow, published_gate, wiring  # noqa: F401

from apps.aiops_k8s_gateway.investigation_candidates import CandidateError


def retained(f):
    tables = ("investigation_action_candidates", "investigation_candidate_changes", "investigation_events",
              "dsh_investigation_inputs", "investigation_action_preflights", "evidence_steps", "tool_calls",
              "connector_commands", "admin_audit")
    with f.state.database.connect() as conn:
        return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in tables}


def read_candidate(f, action, **changes):
    with f.state.database.connect() as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        result = f.core.read_candidate_in(conn, f.investigation, action["id"],
            changes.get("version", action["version"]), now=changes.get("now", f.state.now[0]))
        assert conn.total_changes == 0 and conn.in_transaction
        return result


def materialize(f, action):
    with f.state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return f.core.candidate_in(conn, f.investigation, action["id"], action["version"], now=f.state.now[0])


def forbid_io(f, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Candidate read attempted external I/O")
    monkeypatch.setattr(f.source, "send_hook", unexpected)
    monkeypatch.setattr(f.runtime, "submit", unexpected)
    monkeypatch.setattr(f.runtime, "health", unexpected)


def test_accepted_evidence_candidate_read_is_current_without_feed_materialization(gate_workflow, monkeypatch):  # noqa: F811 - imported pytest fixture
    f = gate_workflow.start()
    action = published_gate(f)["recommended_actions"][0]
    assert action["gate"]["status"] == "complete"
    forbid_io(f, monkeypatch)
    before = retained(f)
    current = read_candidate(f, action)
    assert current is not None and current["gate_revision"] == 1
    assert current["action_reference"] == f.action_reference
    assert current["anchor"] == {"metadata": {"uid": "uid-checkout"}}
    assert read_candidate(f, action) == current
    assert read_candidate(f, action, version=action["version"] + 1) is None
    assert retained(f) == before
    assert materialize(f, action) == current
    after = retained(f)
    assert read_candidate(f, action) == current and retained(f) == after


@pytest.mark.parametrize("cause", ["expiry", "source", "binding", "environment", "registration", "round", "cycle"])
def test_accepted_evidence_candidate_revalidation_never_writes_invalidation(gate_workflow, monkeypatch, cause):  # noqa: F811 - imported pytest fixture
    f = gate_workflow.start()
    action = published_gate(f)["recommended_actions"][0]
    assert materialize(f, action) is not None
    if cause == "expiry":
        f.state.now[0] += 301
    elif cause == "source":
        f.incidents.test_sources.revoke("test-source", expected_revision=1, session=f.state.session("admin"),
            reason="withdraw source", request_id="revoke")
    elif cause == "registration":
        session = f.state.session("admin")
        f.state.now[0] += 1
        f.state.sessions.mark_fresh(session.token)
        f.registry.transition(f.action_reference["action_revision"], state="disabled", expected_seq=3,
            session=session, reason="disable", request_id="disable")
    elif cause == "round":
        f.incidents.reinvestigate(f.incident, session=f.state.session(), idempotency_key="explicit-new-round")
    else:
        # Controlled owner-state drift, never fabricated Evidence or a Gate.
        with f.state.database.connect() as conn:
            if cause == "binding":
                conn.execute("UPDATE resource_bindings SET revision=revision+1 WHERE id=?", (f.state.binding_id,))
            elif cause == "environment":
                conn.execute("""UPDATE clusters SET environment=CASE environment
                    WHEN 'prod' THEN 'test' ELSE 'prod' END WHERE cluster_id='cluster-test'""")
            else:
                conn.execute("UPDATE incidents SET cycle_id=cycle_id+1 WHERE id=?", (f.incident,))
    forbid_io(f, monkeypatch)
    before = retained(f)
    assert read_candidate(f, action) is None
    assert read_candidate(f, action) is None
    assert retained(f) == before
    assert materialize(f, action) is None  # The original feed path still owns invalidation writes.
    after = retained(f)
    assert len(after["investigation_candidate_changes"]) == len(before["investigation_candidate_changes"]) + 1
    assert materialize(f, action) is None and retained(f) == after


def test_accepted_evidence_candidate_read_requires_caller_transaction(gate_workflow):  # noqa: F811 - imported pytest fixture
    f = gate_workflow.start()
    action = published_gate(f)["recommended_actions"][0]
    with f.state.database.connect() as conn:
        with pytest.raises(CandidateError, match="transaction_required"):
            f.core.read_candidate_in(conn, f.investigation, action["id"], action["version"], now=f.state.now[0])
        conn.execute("BEGIN")
        for version, now in ((True, f.state.now[0]), (0, f.state.now[0]), (1, float("nan"))):
            with pytest.raises(CandidateError, match="invalid_request"):
                f.core.read_candidate_in(conn, f.investigation, action["id"], version, now=now)

# Stage 2 composes the same real published fixture with the new owner. The
# original stage-1 selectors above are deliberately excluded from this run.
def automation_owner(f, *, limits=None):
    import itertools

    from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
    from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
    from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
    from apps.aiops_k8s_gateway.investigation_automation_evidence import (
        InvestigationAutomationEvidence,
    )
    from apps.aiops_k8s_gateway.investigation_evidence import InvestigationEvidenceSink
    from apps.aiops_k8s_gateway.observability_reads import ObservabilityReads
    from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolLimits

    serial = itertools.count(100000)
    reader = ObservabilityReads(f.source.registry, audit=GatewayAudit(f.state.database, clock=lambda: f.state.now[0]),
        clock=lambda: f.state.now[0], monotonic=lambda: f.source.ticks[0], fact_id=lambda: f"auto-fact-{next(serial)}")
    tools = ToolAccess(f.state.database, f.core.reads, f.tool_fixture.registry, f.tool_fixture.read_manifest,
        lambda **_: {**f.runtime.health(), "tool_proxy": "alive"},
        {"investigation": DshInvestigations.check_tool_context_in,
         "investigation_automation": lambda conn, ctx: owner.check_tool_context_in(conn, ctx)},
        authorization=f.state.authorization, chats=ChatSessions(f.state.database), mcp=f.source.registry,
        observability_reads=reader, clock=lambda: f.state.now[0], monotonic=lambda: f.source.ticks[0],
        handle_factory=lambda: f"auto-{next(serial):038d}", id_factory=lambda: f"auto-call-{next(serial)}",
        limits=limits or ToolLimits(), acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    owner = InvestigationAutomationEvidence(f.state.database, investigations=f.core, reads=f.core.reads, tools=tools,
        authorization=f.state.authorization, clock=lambda: f.state.now[0], id_factory=lambda: f"acquisition-{next(serial)}",
        max_result_bytes=min(96*1024, limits.max_result_bytes) if limits else 96*1024)
    owner.test_reader = reader
    return owner


def published_automation(f):
    f.start()
    action = published_gate(f)["recommended_actions"][0]
    current = read_candidate(f, action)
    assert current is not None
    return current


def evidence_specs():
    return [{"evidence": {"tool_revision": revision, "arguments": arguments}}
            for revision, arguments in (
                ("query_metrics@1", {"metric": "pod_ready", "end": "2026-11-01T12:00:00Z", "window": "1h"}),
                ("query_logs@1", {"end": "2026-11-01T12:00:00Z", "window": "1h"}))]


def accepted_automation(f, owner, candidate):
    with f.state.database.connect() as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        result = owner.accepted_evidence_in(conn, candidate, now=f.state.now[0])
        assert conn.total_changes == 0 and conn.in_transaction
        return result


def test_acquisition_new_published_reads_are_durable_and_original_input_is_unchanged(gate_workflow):  # noqa: F811
    from aiops.contracts.governed_action import AUTOMATION_EXECUTION_AVAILABLE

    f = gate_workflow
    candidate = published_automation(f)
    owner = automation_owner(f)
    before = retained(f)
    sent, commands, inputs = len(f.source.sent), len(f.sent), len(f.runtime.inputs)
    receipt = owner.acquire(candidate, evidence_specs(), request_id="new-evidence")
    assert receipt["status"] == "accepted" and set(receipt) == {"acquisition_id", "input_id", "status", "reason"}
    assert len(f.source.sent) == sent+4 and len(f.sent) == commands+1 and len(f.runtime.inputs) == inputs
    after = retained(f)
    assert after["dsh_investigation_inputs"] == before["dsh_investigation_inputs"]
    assert after["investigation_action_preflights"] == before["investigation_action_preflights"]
    material = accepted_automation(f, owner, candidate)
    assert material["acquisition_id"] == receipt["acquisition_id"]
    assert [item["evidence"] for item in material["facts"]] == [c["evidence"] for c in evidence_specs()]
    assert material["preflight"]["fact_id"] not in str(before["investigation_action_preflights"])
    assert len(material["receipt"]["fact_json"]) > 0 and len(material["associations"]) == 2
    # Reopen the concrete owner; no closure or acquire preview supplies facts.
    again = automation_owner(f)
    assert accepted_automation(f, again, candidate) == material
    assert again.acquire(candidate, evidence_specs(), request_id="duplicate") == receipt
    assert len(f.source.sent) == sent+4 and len(f.sent) == commands+1 and len(f.runtime.inputs) == inputs
    with f.state.database.connect() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        grant = conn.execute("SELECT g.* FROM tool_grants g JOIN tool_grant_authorizations a ON a.grant_id=g.id "
            "WHERE a.automation_acquisition_id=?", (receipt["acquisition_id"],)).fetchone()
        assert grant["calls_used"] == grant["max_calls"] == 2
        assert grant["result_bytes_used"] == material["result_bytes"] <= grant["max_result_bytes"]
    assert AUTOMATION_EXECUTION_AVAILABLE is False


def acquisition_rows(f):
    tables = ("investigation_automation_acquisitions", "investigation_automation_preflights",
              "investigation_automation_receipts")
    with f.state.database.connect() as conn:
        return {table: [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")] for table in tables}


def invalidate(f, cause):
    if cause == "source":
        f.incidents.test_sources.revoke("test-source", expected_revision=1, session=f.state.session("admin"),
            reason="withdraw", request_id="automation-revoke")
    elif cause == "registration":
        session = f.state.session("admin")
        f.state.now[0] += .01
        f.state.sessions.mark_fresh(session.token)
        f.registry.transition(f.action_reference["action_revision"], state="disabled", expected_seq=3,
            session=session, reason="disable", request_id="automation-disable")
    elif cause == "integration":
        row = f.source.registry.get("prom-test")
        f.source.registry.update("prom-test", name=row["name"], endpoint=row["endpoint"], credential=None,
            capabilities=row["capabilities"], scopes=row["scopes"], enabled=False,
            expected_revision=row["revision"],
            actor_id="admin", reason="disable", request_id="automation-source-disable")
    elif cause == "expiry":
        f.state.now[0] += 121
    elif cause == "round":
        f.incidents.reinvestigate(f.incident, session=f.state.session(), idempotency_key="automation-new-round")
    else:
        with f.state.database.connect() as conn:
            if cause == "binding":
                conn.execute("UPDATE resource_bindings SET revision=revision+1 WHERE id=?", (f.state.binding_id,))
            elif cause == "environment":
                conn.execute("UPDATE clusters SET environment=CASE environment WHEN 'prod' THEN 'test' ELSE 'prod' END")
            elif cause == "cycle":
                conn.execute("UPDATE incidents SET cycle_id=cycle_id+1 WHERE id=?", (f.incident,))
            else:
                raise AssertionError(cause)


@pytest.mark.parametrize("cause", ["source", "registration", "integration", "expiry", "binding", "environment", "cycle", "round"])
def test_acquisition_current_gate_changes_during_preflight_withhold_new_material(gate_workflow, monkeypatch, cause):  # noqa: F811
    from apps.aiops_k8s_gateway.investigation_automation_evidence import (
        AutomationEvidenceError,
    )

    f = gate_workflow
    candidate = published_automation(f)
    owner = automation_owner(f)
    original = f.state.finish_read
    def finish(*args, **kwargs):
        value = original(*args, **kwargs)
        invalidate(f, cause)
        return value
    monkeypatch.setattr(f.state, "finish_read", finish)
    sent = len(f.source.sent)
    with pytest.raises((ValueError, RuntimeError)):
        owner.acquire(candidate, evidence_specs(), request_id="drift")
    assert len(f.source.sent) == sent
    rows = acquisition_rows(f)
    assert len(rows["investigation_automation_acquisitions"]) == 1
    assert rows["investigation_automation_receipts"][0]["outcome"] != "accepted"
    with pytest.raises((ValueError, AutomationEvidenceError)):
        accepted_automation(f, owner, candidate)
    commands = len(f.sent)
    try:
        automation_owner(f).acquire(candidate, evidence_specs(), request_id="no-retry")
    except ValueError:
        pass
    assert len(f.sent) == commands and len(f.source.sent) == sent


@pytest.mark.parametrize("phase", ["ownership", "main", "after_accept"])
def test_acquisition_s3_source_revalidation_before_and_after_acceptance(gate_workflow, phase):  # noqa: F811
    f = gate_workflow
    candidate = published_automation(f)
    owner = automation_owner(f)
    sent = len(f.source.sent)
    original = f.source.send_hook
    def send(source, request):
        original(source, request)
        if request["phase"] == phase:
            invalidate(f, "integration")
    f.source.send_hook = send
    if phase == "after_accept":
        owner.acquire(candidate, evidence_specs(), request_id="current-source")
        invalidate(f, "integration")
    else:
        with pytest.raises(ValueError):
            owner.acquire(candidate, evidence_specs(), request_id="current-source")
        assert len(f.source.sent) <= sent + (1 if phase == "ownership" else 2)
    with pytest.raises(ValueError):
        accepted_automation(f, owner, candidate)
    commands, count = len(f.sent), len(f.source.sent)
    try:
        automation_owner(f).acquire(candidate, evidence_specs(), request_id="source-no-retry")
    except ValueError:
        pass
    assert (len(f.sent), len(f.source.sent)) == (commands, count)


@pytest.mark.parametrize("failure", ["preflight", "accept", "step", "receipt", "audit", "partial", "preview"])
def test_acquisition_delivery_failures_never_publish_usable_receipts(gate_workflow, monkeypatch, failure):  # noqa: F811
    import sqlite3

    from apps.aiops_k8s_gateway.observability_reads import PreparedObservation

    f = gate_workflow
    candidate = published_automation(f)
    owner = automation_owner(f)
    if failure in ("preflight", "step", "receipt", "audit"):
        targets = {
            "preflight": ("INSERT", "investigation_automation_preflights", "1"),
            "step": ("UPDATE", "evidence_steps", "NEW.state='succeeded' AND NEW.id LIKE 'tool:%'"),
            "receipt": ("INSERT", "investigation_automation_receipts", "NEW.outcome='accepted'"),
            "audit": ("INSERT", "admin_audit", "NEW.action='automation_evidence' AND NEW.result='accepted'"),
        }
        operation, table, when = targets[failure]
        with f.state.database.connect() as conn:
            conn.execute(f"CREATE TRIGGER injected_delivery_failure BEFORE {operation} ON {table} "
                         f"WHEN {when} BEGIN SELECT RAISE(ABORT,'injected delivery failure'); END")
    elif failure == "accept":
        def reject(*args, **kwargs):
            raise RuntimeError("acceptance failed")
        monkeypatch.setattr(owner.test_reader, "accept_in", reject)
    elif failure == "partial":
        f.gap = True
    else:
        original = owner.test_reader.read
        def preview(*args, **kwargs):
            prepared = original(*args, **kwargs)
            assert type(prepared) is PreparedObservation
            return prepared.fact  # Deliberate non-accepted preview, never an accepted fixture.
        monkeypatch.setattr(owner.test_reader, "read", preview)
    with pytest.raises((ValueError, RuntimeError, sqlite3.Error)):
        owner.acquire(candidate, evidence_specs(), request_id="fault")
    with pytest.raises(ValueError):
        accepted_automation(f, owner, candidate)
    before = (len(f.sent), len(f.source.sent))
    result = automation_owner(f).acquire(candidate, evidence_specs(), request_id="fault-no-replay")
    assert result["status"] in ("failed", "unknown")
    assert (len(f.sent), len(f.source.sent)) == before
    assert acquisition_rows(f)["investigation_automation_receipts"][0]["fact_json"] == "[]"


def test_acquisition_concurrent_claim_and_interrupted_unknown_are_not_replayed(gate_workflow, monkeypatch):  # noqa: F811
    import threading
    from concurrent.futures import ThreadPoolExecutor

    f = gate_workflow
    candidate = published_automation(f)
    owner = automation_owner(f)
    entered, release = threading.Event(), threading.Event()
    original = f.state.finish_read
    def finish(*args, **kwargs):
        entered.set()
        assert release.wait(20)
        return original(*args, **kwargs)
    monkeypatch.setattr(f.state, "finish_read", finish)
    commands, sent = len(f.sent), len(f.source.sent)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(owner.acquire, candidate, evidence_specs(), request_id="claim-first")
        assert entered.wait(20)
        duplicate = automation_owner(f).acquire(candidate, evidence_specs(), request_id="claim-concurrent")
        assert duplicate["status"] == "unknown" and len(f.sent) == commands+1
        release.set()
        assert pending.result(timeout=30)["status"] == "accepted"
    assert len(f.sent) == commands+1 and len(f.source.sent) == sent+4
    assert len(acquisition_rows(f)["investigation_automation_acquisitions"]) == 1


def test_acquisition_unknown_after_process_interrupt_survives_reopen(gate_workflow, monkeypatch):  # noqa: F811
    f = gate_workflow
    candidate = published_automation(f)
    owner = automation_owner(f)
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt("synthetic process interruption")
    monkeypatch.setattr(f.state, "finish_read", interrupted)
    with pytest.raises(KeyboardInterrupt):
        owner.acquire(candidate, evidence_specs(), request_id="interrupted")
    before = (len(f.sent), len(f.source.sent))
    rows = acquisition_rows(f)
    assert rows["investigation_automation_receipts"] == []
    assert automation_owner(f).acquire(candidate, evidence_specs(), request_id="after-reopen")["status"] == "unknown"
    assert (len(f.sent), len(f.source.sent)) == before
    with pytest.raises(ValueError):
        accepted_automation(f, owner, candidate)


@pytest.fixture
def schema97_state(tmp_path, monkeypatch):
    # Register the actual 97 owner, not main's default set ending at 95.
    from dsh_gateway_fixtures import gateway_state

    from apps.aiops_k8s_gateway import (  # noqa: F401
        automation_execution,
        connector_command_governed_schema,
        gateway_db,
        governed_action_schema,
        governed_action_spec_schema,
        kubernetes_change_executions,
        remediation_policy_schema,
    )
    from apps.aiops_k8s_gateway.investigation_automation_evidence_schema import (
        MIGRATIONS,
    )

    with monkeypatch.context() as before:
        before.delitem(gateway_db._MIGRATIONS, 98)
        state = gateway_state(tmp_path)
        with state.database.connect() as conn:
            versions = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
            assert max(versions) == 97 and {94, 96, 97} <= versions and 98 not in versions
            assert conn.execute("SELECT after_event_id FROM automation_candidate_cursor").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM automation_evaluations").fetchone()[0] == 0
            snapshot = [tuple(row) for row in conn.execute("SELECT * FROM sqlite_master ORDER BY type,name")]
    assert gateway_db._MIGRATIONS[98] == MIGRATIONS[0][1]
    return state, snapshot


def raw_schema(state):
    import sqlite3

    with sqlite3.connect(state.database.db_path) as conn:
        return [tuple(row) for row in conn.execute("SELECT * FROM sqlite_master ORDER BY type,name")]


def test_schema98_actual97_upgrade_new_install_and_reopen_match(schema97_state, tmp_path):
    from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase

    state, before = schema97_state
    assert not any("investigation_automation_acquisitions" == row[1] for row in before)
    with state.database.connect() as conn:
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 98
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert "automation_acquisition_id" in {row[1] for row in conn.execute("PRAGMA table_info(tool_grant_authorizations)")}
        assert conn.execute("SELECT count(*) FROM automation_evaluations").fetchone()[0] == 0
        assert conn.execute("SELECT after_event_id FROM automation_candidate_cursor").fetchone()[0] == 0
    installed = raw_schema(state)
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=98").fetchone()[0] == 1
    assert raw_schema(state) == installed
    fresh = GatewayDatabase(tmp_path / "fresh" / "new.db")
    with fresh.connect() as conn:
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 98
        assert [tuple(row) for row in conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")] == [
            row[:3]+row[4:] for row in installed]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("failure", ["ddl", "version"])
def test_schema98_ddl_and_version_registration_failure_atomically_restore97(schema97_state, monkeypatch, failure):
    import sqlite3

    from apps.aiops_k8s_gateway import gateway_db
    from apps.aiops_k8s_gateway.investigation_automation_evidence_schema import (
        MIGRATIONS,
    )

    state, before = schema97_state
    if failure == "ddl":
        monkeypatch.setitem(gateway_db._MIGRATIONS, 98, MIGRATIONS[0][1] + "\nSELECT * FROM injected_missing_table;\n")
    else:
        with sqlite3.connect(state.database.db_path) as conn:
            conn.execute("""CREATE TRIGGER reject_version98 BEFORE INSERT ON schema_migrations WHEN NEW.version=98
                BEGIN SELECT RAISE(ABORT,'injected version failure'); END""")
        before = raw_schema(state)
    with pytest.raises(sqlite3.Error, match="injected"):
        state.database.connect()
    assert raw_schema(state) == before
    with sqlite3.connect(state.database.db_path) as conn:
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 97
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        if failure == "version":
            conn.execute("DROP TRIGGER reject_version98")
    monkeypatch.setitem(gateway_db._MIGRATIONS, 98, MIGRATIONS[0][1])
    with state.database.connect() as conn:
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 98
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_schema98_real_accepted_associations_are_immutable_and_foreign_key_bound(gate_workflow):  # noqa: F811
    import hashlib
    import json
    import sqlite3

    from aiops.contracts.dsh import canonical_json

    f = gate_workflow
    candidate = published_automation(f)
    owner = automation_owner(f)
    receipt = owner.acquire(candidate, evidence_specs(), request_id="schema-associations")
    rows = acquisition_rows(f)
    with f.state.database.connect() as conn:
        for table in rows:
            for operation in (f"UPDATE {table} SET acquisition_id=acquisition_id" if table != "investigation_automation_acquisitions"
                              else f"UPDATE {table} SET id=id", f"DELETE FROM {table}"):
                with pytest.raises(sqlite3.IntegrityError, match="immutable|retained"):
                    conn.execute(operation)
            record = rows[table][0]
            columns = list(record)
            sql = f"INSERT OR REPLACE INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
            with pytest.raises(sqlite3.IntegrityError, match="retained"):
                conn.execute(sql, [record[c] for c in columns])
        original = dict(rows["investigation_automation_acquisitions"][0])
        bad = {**original, "id": "missing-ra", "action_id": "missing-ra"}
        content = {**json.loads(bad["candidate_json"]), "id": "missing-ra"}
        bad.update(candidate_json=canonical_json(content).decode(), candidate_digest=hashlib.sha256(canonical_json(content)).hexdigest())
        columns = list(bad)
        sql = f"INSERT INTO investigation_automation_acquisitions ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            conn.execute(sql, [bad[c] for c in columns])
        with pytest.raises(sqlite3.IntegrityError, match="automation receipt bounds mismatch"):
            conn.execute("INSERT INTO investigation_automation_receipts VALUES('absent','unknown','interrupted','[]','[]','[]',0,1)")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert accepted_automation(f, owner, candidate)["acquisition_id"] == receipt["acquisition_id"]


@pytest.mark.parametrize("mode", ["model", "request", "arguments", "revision"])
def test_acquisition_internal_grant_rejects_model_route_and_inexact_calls_before_read(gate_workflow, monkeypatch, mode):  # noqa: F811
    from apps.aiops_k8s_gateway.tool_access import ToolAccessError

    f = gate_workflow
    candidate = published_automation(f)
    owner = automation_owner(f)
    # Even a genuine still-active original capability cannot acquire after publication.
    original_call = {"capability": f.runtime.grants[-1]["capability"], "native_id": next(iter(f.runtime.views)),
        "input_operation_id": candidate["input_id"], "request_id": "f"*32, "tool_call_id": "published",
        "tool": "query_metrics", "tool_version": 1, "arguments": evidence_specs()[0]["evidence"]["arguments"]}
    before = (len(f.sent), len(f.source.sent))
    with pytest.raises(ToolAccessError):
        f.tools.invoke(original_call, transport_key_id="model", transport_epoch=f.runtime.epoch, http_request_id="published")
    assert (len(f.sent), len(f.source.sent)) == before
    invoke = owner.tools.invoke_automation
    def wrong_call(call, **kwargs):
        changed = {**call}
        if mode == "model":
            return owner.tools.invoke(changed, transport_key_id="model", transport_epoch=kwargs["transport_epoch"],
                                      http_request_id="internal-grant-on-model-route")
        if mode == "request":
            changed["request_id"] = "e"*32
        elif mode == "arguments":
            changed["arguments"] = {**changed["arguments"], "window": "5m"}
        else:
            changed.update(tool="query_logs", arguments=evidence_specs()[1]["evidence"]["arguments"])
        return invoke(changed, **kwargs)
    monkeypatch.setattr(owner.tools, "invoke_automation", wrong_call)
    with pytest.raises(ToolAccessError):
        owner.acquire(candidate, evidence_specs(), request_id="exact-spec")
    assert len(f.source.sent) == before[1] and len(f.sent) == before[0]+1
    assert acquisition_rows(f)["investigation_automation_receipts"][0]["outcome"] == "failed"
    with pytest.raises(ValueError):
        accepted_automation(f, automation_owner(f), candidate)


def test_acquisition_accepted_projection_expires_without_io_or_retention_refresh(gate_workflow, monkeypatch):  # noqa: F811
    f = gate_workflow
    candidate = published_automation(f)
    owner = automation_owner(f)
    owner.acquire(candidate, evidence_specs(), request_id="expiry-read")
    before, rows = retained(f), acquisition_rows(f)
    forbid_io(f, monkeypatch)
    f.state.now[0] += 301
    for _ in range(2):
        with pytest.raises(ValueError):
            accepted_automation(f, automation_owner(f), candidate)
    assert retained(f) == before and acquisition_rows(f) == rows


def test_acquisition_claim_audit_failure_leaves_no_claim_and_no_read(gate_workflow):  # noqa: F811
    import sqlite3

    f = gate_workflow
    candidate = published_automation(f)
    owner = automation_owner(f)
    with f.state.database.connect() as conn:
        conn.execute("""CREATE TRIGGER reject_claim_audit BEFORE INSERT ON admin_audit
            WHEN NEW.action='automation_evidence' AND NEW.result='claimed'
            BEGIN SELECT RAISE(ABORT,'claim audit failure'); END""")
    before = (len(f.sent), len(f.source.sent))
    with pytest.raises(sqlite3.Error, match="claim audit failure"):
        owner.acquire(candidate, evidence_specs(), request_id="claim-audit")
    assert all(not rows for rows in acquisition_rows(f).values())
    assert (len(f.sent), len(f.source.sent)) == before


def test_acquisition_real_byte_budget_withholds_result_and_does_not_retry(gate_workflow):  # noqa: F811
    from apps.aiops_k8s_gateway.tool_access import ToolAccessError, ToolLimits

    f = gate_workflow
    candidate = published_automation(f)
    owner = automation_owner(f, limits=ToolLimits(max_result_bytes=10))
    with pytest.raises(ToolAccessError) as denied:
        owner.acquire(candidate, evidence_specs(), request_id="bounded")
    assert denied.value.code == "budget_exhausted"
    with f.state.database.connect() as conn:
        grant = conn.execute("SELECT g.* FROM tool_grants g JOIN tool_grant_authorizations a ON a.grant_id=g.id "
                             "WHERE a.automation_acquisition_id IS NOT NULL").fetchone()
        calls = conn.execute("SELECT state,result_bytes FROM tool_calls WHERE tool_grant_id=?", (grant["id"],)).fetchall()
        assert grant["result_bytes_used"] == 0 and grant["max_result_bytes"] == 10
        assert grant["calls_used"] == 1 and grant["max_calls"] == 2
        assert len(calls) == 1 and calls[0]["state"] == "failed"
        assert conn.execute("SELECT count(*) FROM tool_fact_payloads WHERE tool_call_id IN "
                            "(SELECT id FROM tool_calls WHERE tool_grant_id=?)", (grant["id"],)).fetchone()[0] == 0
    before = (len(f.sent), len(f.source.sent))
    assert automation_owner(f).acquire(candidate, evidence_specs(), request_id="bounded-reopen")["status"] == "failed"
    assert (len(f.sent), len(f.source.sent)) == before
    with pytest.raises(ValueError):
        accepted_automation(f, owner, candidate)
