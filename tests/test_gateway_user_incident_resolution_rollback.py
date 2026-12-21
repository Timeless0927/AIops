"""Resolution uses completed inverse results without rewriting failed forward history."""

import json
from contextlib import closing

import pytest
from test_gateway_kubernetes_plan_execution import _result, _run_next, _system


def _begin_rollback(tmp_path, *, error_code="post_check_failed"):
    db, owner, _, now, _ = _system(tmp_path, count=2, rollback_policy="rollback_completed")
    _run_next(db, owner, now, _result(ordinal=1))
    _run_next(db, owner, now, _result(status="failed", error_code=error_code, ordinal=2))
    return db, owner, now


def _blockers(db, owner):
    with closing(db.connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        return owner.resolution_blockers_in(conn, "incident-1")


def _forward_history(db):
    with closing(db.connect()) as conn:
        return [tuple(row) for row in conn.execute(
            "SELECT id,result_json FROM kubernetes_change_execution_steps "
            "WHERE direction='forward' ORDER BY ordinal",
        )]


def _complete(db, owner, now, *, error_code="post_check_failed"):
    history = _forward_history(db)
    if error_code == "post_check_failed":
        _run_next(db, owner, now, _result(ordinal=2))
    _run_next(db, owner, now, _result(ordinal=1))
    assert owner.for_phase("phase-1")["status"] == "rolled_back"
    assert _forward_history(db) == history
    return history


def test_owner_terminal_api_failure_rollback_releases_resolution_gate(tmp_path):
    db, owner, now = _begin_rollback(tmp_path, error_code="kubernetes_api_rejected")
    _complete(db, owner, now, error_code="kubernetes_api_rejected")
    assert _blockers(db, owner) == []


def test_completed_conditional_rollback_releases_resolution_gate(tmp_path):
    db, owner, now = _begin_rollback(tmp_path)
    history = _complete(db, owner, now)
    assert json.loads(history[-1][1])["execution"]["post_checks"][0]["status"] == "failed"
    assert _blockers(db, owner) == []
    assert _forward_history(db) == history
    with closing(db.connect()) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert tuple(conn.execute(
            "SELECT execution_status,orchestration_status FROM change_plan_phases",
        ).fetchone()) == ("executing", "rolled_back")


def test_incomplete_rollback_keeps_resolution_blocked(tmp_path):
    db, owner, now = _begin_rollback(tmp_path)
    assert _blockers(db, owner)
    _run_next(db, owner, now, _result(ordinal=2))
    assert owner.for_phase("phase-1")["status"] == "rolling_back"
    assert _blockers(db, owner)


@pytest.mark.parametrize("error_code", ["post_check_failed", "execution_outcome_unknown"])
def test_rollback_failed_postcheck_or_unknown_keeps_resolution_blocked(tmp_path, error_code):
    db, owner, now = _begin_rollback(tmp_path)
    _run_next(db, owner, now, _result(status="failed", error_code=error_code, ordinal=2))
    assert owner.for_phase("phase-1")["status"] in {"rollback_failed", "unknown_outcome"}
    assert _blockers(db, owner)


@pytest.mark.parametrize("damage", [
    "missing_source", "swapped_sources", "wrong_inverse", "missing_completion",
    "missing_result", "failed_postcheck", "command_result", "command_unknown",
    "source_completion", "cancelled_inverse",
])
def test_terminal_rollback_requires_exact_source_and_trusted_check(tmp_path, damage):
    db, owner, now = _begin_rollback(tmp_path)
    history = _complete(db, owner, now)
    with closing(db.connect()) as conn, conn:
        rollback = conn.execute(
            "SELECT * FROM kubernetes_change_execution_steps "
            "WHERE direction='rollback' ORDER BY ordinal",
        ).fetchall()
        step = rollback[0]
        if damage == "missing_source":
            conn.execute("UPDATE kubernetes_change_execution_steps SET source_step_id=NULL WHERE id=?", (step["id"],))
        elif damage == "swapped_sources":
            conn.execute("UPDATE kubernetes_change_execution_steps SET source_step_id=NULL WHERE direction='rollback'")
            for item, source in zip(rollback, reversed(rollback), strict=True):
                conn.execute("UPDATE kubernetes_change_execution_steps SET source_step_id=? WHERE id=?",
                             (source["source_step_id"], item["id"]))
        elif damage == "wrong_inverse":
            change = json.loads(step["change_json"])
            change["target"]["name"] = "unrelated-workload"
            conn.execute("UPDATE kubernetes_change_execution_steps SET change_json=? WHERE id=?",
                         (json.dumps(change), step["id"]))
        elif damage == "missing_completion":
            conn.execute("UPDATE kubernetes_change_execution_steps SET completed_at=NULL WHERE id=?", (step["id"],))
        elif damage == "source_completion":
            conn.execute("UPDATE kubernetes_change_execution_steps SET completed_at=NULL WHERE id=?", (step["source_step_id"],))
        elif damage == "cancelled_inverse":
            conn.execute("UPDATE kubernetes_change_execution_steps SET status='cancelled' WHERE id=?", (step["id"],))
        elif damage in {"missing_result", "failed_postcheck"}:
            result = json.loads(step["result_json"])
            if damage == "missing_result":
                result.pop("execution")
            else:
                result["execution"]["post_checks"][0]["status"] = "failed"
            conn.execute("UPDATE kubernetes_change_execution_steps SET result_json=? WHERE id=?",
                         (json.dumps(result), step["id"]))
        elif damage == "command_result":
            conn.execute("UPDATE connector_commands SET result_json=NULL WHERE id=?", (step["command_id"],))
        else:
            conn.execute("UPDATE connector_commands SET status='unknown_outcome' WHERE id=?", (step["command_id"],))
    assert _blockers(db, owner), damage
    assert _forward_history(db) == history
