"""Durable tool budgets through public ToolAccess and real isolated SQLite."""
import sqlite3
import itertools
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from apps.aiops_k8s_gateway.tool_access import ToolAccessError, ToolLimits
from dsh_gateway_fixtures import deployment
from tool_access_fixtures import tool_state, rows, query_count, change, reads_with_wait


def issue(f, session_limit=None):
    stage = f.core.stage_snapshot()
    with f.state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return f.core.issue_grant_in(conn, stage, principal=f.principal, scope=f.scope,
            context_kind="chat", context_id="chat-1", native_id="native-1",
            issuing_input_id="next-input", tools=("k8s_deployment_status@1",), session_limit=session_limit)


def budget(f):
    with f.state.database.connect() as conn:
        return f.core.budget_state_in(conn, context_kind="chat", context_id="chat-1")


def denied(f, code):
    with pytest.raises(ToolAccessError) as exc:
        f.invoke()
    assert exc.value.code == code
    assert rows(f, "tool_calls")[-1]["error_code"] == code
    assert rows(f, "admin_audit")[-1]["result"] == code


def test_defaults_and_no_budget_for_absent_session(tmp_path):
    f = tool_state(tmp_path)
    assert (f.grant["max_calls"], f.grant["max_result_bytes"]) == (24, 96 * 1024)
    assert budget(f) == {"state": "available", "calls_used": 0, "max_calls": 24,
                         "result_bytes_used": 0, "max_result_bytes": 96 * 1024}
    with f.state.database.connect() as conn:
        assert f.core.budget_state_in(conn, context_kind="chat", context_id="absent") is None


def test_last_call_success_is_available_until_real_denial_and_new_grant_resets(tmp_path):
    f = tool_state(tmp_path, limits=ToolLimits(max_calls=1))
    assert f.invoke()["budget"]["calls_remaining"] == 0
    assert budget(f)["state"] == "available"
    denied(f, "budget_exhausted")
    assert query_count(f) == 1 and budget(f)["state"] == "budget_exhausted"
    f.grant = issue(f)
    assert budget(f)["state"] == "available"
    assert f.invoke()["status"] == "fetched"


def test_expiry_is_durable_only_after_request_and_precedes_grant_exhaustion(tmp_path):
    f = tool_state(tmp_path, limits=ToolLimits(max_calls=1))
    f.invoke()
    denied(f, "budget_exhausted")
    f.state.now[0] += 900
    assert budget(f)["state"] == "budget_exhausted"
    denied(f, "grant_expired")
    assert budget(f)["state"] == "grant_expired" and query_count(f) == 1
    f.grant = issue(f)
    assert budget(f)["state"] == "available"


def test_expiry_during_delivery_is_exact_withheld_and_never_pins_anchor(tmp_path):
    f = tool_state(tmp_path)
    def wait(command_id):
        result = f.state.finish_read(command_id)
        f.state.now[0] += 900
        # Refresh heartbeat only; authorization remains real and independent of grant expiry.
        f.state.enrollments.heartbeat("connector-test-secret", "connector-test", "cluster-test",
            status="online", failure_summary="", request_id="late-heartbeat")
        return result
    f.core = f.build(reads_with_wait(f, wait))
    denied(f, "grant_expired")
    assert rows(f, "tool_calls")[-1]["state"] == "withheld"
    assert rows(f, "tool_calls")[-1]["command_ref"]
    assert rows(f, "tool_session_anchors") == rows(f, "tool_fact_payloads") == []
    assert budget(f)["state"] == "grant_expired"


def test_failed_nonfetched_results_do_not_accumulate_or_close_session(tmp_path):
    f = tool_state(tmp_path)
    f.grant = issue(f, 1)
    f.core = f.build(reads_with_wait(f, lambda command_id: f.state.commands.get(command_id)))
    assert f.invoke()["status"] == "pending"
    assert budget(f)["state"] == "available"
    assert rows(f, "tool_grants")[-1]["result_bytes_used"] == 0
    assert rows(f, "tool_session_anchors") == []
    assert issue(f, 1) is not None


def test_cross_grant_fetched_only_exact_boundary_and_permanent_refusal(tmp_path):
    ids = itertools.count()
    f = tool_state(tmp_path, id_factory=lambda: f"tool-{next(ids):032x}")
    f.invoke()
    size = rows(f, "tool_calls")[0]["result_bytes"]
    f.grant = issue(f, size * 2)
    assert rows(f, "tool_grants")[-1]["max_session_result_bytes"] == size * 2
    assert f.invoke()["status"] == "fetched"
    assert budget(f)["state"] == "available"
    anchors = rows(f, "tool_session_anchors")
    denied(f, "session_budget_exhausted")
    assert sum(c["result_bytes"] for c in rows(f, "tool_calls")) == size * 2
    assert rows(f, "tool_session_anchors") == anchors
    # Reload the real owner; refusal is not an in-memory flag. Session wins over expiry.
    f.core = f.build()
    f.state.now[0] += 900
    denied(f, "session_budget_exhausted")
    assert issue(f, size * 100) is None
    assert issue(f) is None  # Cannot bypass closure with a legacy NULL grant.
    assert len(rows(f, "tool_grants")) == 2
    assert budget(f)["state"] == "session_budget_exhausted"


def test_session_budget_precedes_grant_bytes_and_failure_never_pins_anchor(tmp_path):
    f = tool_state(tmp_path, limits=ToolLimits(max_result_bytes=1))
    f.grant = issue(f, 1)
    denied(f, "session_budget_exhausted")
    assert rows(f, "tool_session_anchors") == rows(f, "tool_fact_payloads") == []
    assert rows(f, "tool_grants")[-1]["result_bytes_used"] == 0


def test_legacy_null_and_new_frozen_limits(tmp_path):
    f = tool_state(tmp_path)
    f.invoke()
    assert rows(f, "tool_grants")[0]["max_session_result_bytes"] is None
    f.grant = issue(f, 1)
    with f.state.database.connect() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE tool_grants SET max_session_result_bytes=2 WHERE state='active'")
    denied(f, "session_budget_exhausted")


@pytest.mark.parametrize("phase", ["expired", "session_delivery"])
def test_denial_audit_failure_rolls_back_call_closure_and_anchor(tmp_path, phase):
    f = tool_state(tmp_path)
    f.grant = issue(f, 1)
    if phase == "expired":
        f.state.now[0] += 900
    change(f, "CREATE TRIGGER fail_budget_audit BEFORE INSERT ON admin_audit "
              "WHEN NEW.action='tool_call_denied' BEGIN SELECT RAISE(ABORT,'audit down'); END")
    with pytest.raises(ToolAccessError) as exc:
        f.invoke()
    assert exc.value.code == "audit_unavailable"
    assert budget(f)["state"] == "available"
    assert rows(f, "tool_session_anchors") == rows(f, "tool_fact_payloads") == []
    if phase == "expired":
        assert rows(f, "tool_calls") == []
    else:
        assert rows(f, "tool_calls")[0]["state"] == "admitted"
    change(f, "DROP TRIGGER fail_budget_audit")
    denied(f, "grant_expired" if phase == "expired" else "session_budget_exhausted")


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "100"])
def test_invalid_session_limit_never_issues(tmp_path, value):
    f = tool_state(tmp_path)
    with pytest.raises(ValueError):
        issue(f, value)
    assert len(rows(f, "tool_grants")) == 1


def test_concurrent_deliveries_serialize_session_bytes_and_only_one_fetches(tmp_path):
    ids = itertools.count()
    f = tool_state(tmp_path, id_factory=lambda: f"tool-{next(ids):032x}")
    f.invoke()
    size = rows(f, "tool_calls")[0]["result_bytes"]
    f.grant = issue(f, size * 2)
    waiting = threading.Barrier(3)
    release = threading.Event()
    def wait(command_id):
        waiting.wait(timeout=5)
        assert release.wait(5)
        return f.state.commands.get(command_id)
    f.core = f.build(reads_with_wait(f, wait))
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(f.invoke, f.call()) for _ in range(2)]
        try:
            waiting.wait(timeout=5)
            for _ in range(2):
                command = f.state.commands.poll("connector-test", "cluster-test", 0)
                assert command is not None
                f.state.commands.start(command["id"], "connector-test", "cluster-test", command["lease_id"])
                f.state.commands.submit_result(command["id"], "connector-test", "cluster-test", command["lease_id"],
                    {"status": "succeeded", "stdout": json.dumps(deployment()), "stderr": "", "exit_code": 0,
                     "truncated": False, "error_code": None, "error_message": None}, request_id="budget-concurrent")
        finally:
            release.set()
        outcomes = []
        for future in futures:
            try:
                outcomes.append(future.result()["status"])
            except ToolAccessError as exc:
                outcomes.append(exc.code)
    assert sorted(outcomes) == ["fetched", "session_budget_exhausted"]
    assert sum(c["result_bytes"] for c in rows(f, "tool_calls") if c["state"] == "fetched") == size * 2
    assert len(rows(f, "tool_fact_payloads")) == 2
    assert issue(f, size * 10) is None
