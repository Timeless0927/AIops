"""Trusted model revision to frozen tool budget and public Chat analysis."""
import pytest

from aiops.contracts.dsh import validate
from apps.aiops_k8s_gateway.dsh_chat import DshChatError
from apps.aiops_k8s_gateway.tool_access import ToolAccessError
from test_gateway_dsh_chat import start
from test_gateway_dsh_tool_access import scene, continuation, rows


def status(f, window=65536):
    return {"readiness": "ready", "configuration_revision": f.runtime.model_revision,
            "context_window_tokens": window, "runtime": {"state": "ready",
            "active_model_revision": f.runtime.model_revision, "runtime_epoch": f.runtime.epoch}}


def invoke(f, request_id="a" * 32):
    from tool_access_fixtures import issuing_input
    call = {"capability": f.runtime.grants[-1]["capability"], "native_id": f.runtime.native_ids[-1],
            "input_operation_id": issuing_input(f, f.runtime.grants[-1]),
            "request_id": request_id, "tool_call_id": "call-1", "tool": "k8s_deployment_status",
            "tool_version": 1, "arguments": {}}
    return f.tools.invoke(call, transport_key_id="key-1", transport_epoch=f.runtime.epoch, http_request_id="budget-test")


@pytest.mark.parametrize("window", [8192, 65536, 1048576])
def test_same_verified_revision_window_frozen_with_integer_policy(tmp_path, window):
    f = scene(tmp_path)
    f.core._model_status = lambda _: status(f, window)
    f.submit(start(f.state.target_id))
    assert rows(f, "tool_grants")[0]["max_session_result_bytes"] == window * 7 // 4
    assert f.runtime.grants[0]["max_calls"] == 24
    assert f.runtime.grants[0]["max_result_bytes"] == 96 * 1024
    view = f.core.analysis(f.session, f.chat_id, request_id="view")
    validate("DshAnalysisView", view)
    assert view["evidence_budget"] == {"state": "available", "calls_used": 0, "max_calls": 24}
    assert view["incomplete_reason"] is None


@pytest.mark.parametrize("window", [None, 0, 8191, 1048577, True, "65536", 65536.0])
def test_missing_or_illegal_window_closes_admission_without_grant_or_dispatch(tmp_path, window):
    f = scene(tmp_path)
    value = status(f, window)
    if window is None:
        del value["context_window_tokens"]
    f.core._model_status = lambda _: value
    with pytest.raises(DshChatError) as exc:
        f.submit(start(f.state.target_id))
    assert exc.value.code == "provider_not_ready"
    assert rows(f, "tool_grants") == rows(f, "dsh_chat_inputs") == []
    assert f.runtime.calls == []


@pytest.mark.parametrize("change", ["revision", "window"])
def test_revision_or_window_switch_before_dispatch_rejects_frozen_grant(tmp_path, change):
    f = scene(tmp_path)
    count = 0
    def changing(_):
        nonlocal count
        count += 1
        value = status(f)
        if count > 1:
            if change == "window":
                value["context_window_tokens"] = 8192
            else:
                value["configuration_revision"] = value["runtime"]["active_model_revision"] = "model-next"
        return value
    f.core._model_status = changing
    with pytest.raises(DshChatError) as exc:
        f.submit(start(f.state.target_id))
    assert exc.value.code == "model_revision_mismatch"
    assert rows(f, "tool_grants")[0]["state"] == "revoked"
    assert f.runtime.calls == []


def test_analysis_uses_durable_expiry_and_explicit_continue_rotates_grant(tmp_path):
    f = scene(tmp_path)
    f.submit(start(f.state.target_id))
    f.state.now[0] += 900
    # Keep authentication valid: expiry under test is the grant, not login.
    f.session = f.state.session()
    f.state.enrollments.heartbeat("connector-test-secret", "connector-test", "cluster-test",
        status="online", failure_summary="", request_id="fresh")
    # The original session used in the grant remains valid in this fixture.
    assert f.core.analysis(f.session, f.chat_id, request_id="before")["incomplete_reason"] is None
    with pytest.raises(ToolAccessError) as exc:
        invoke(f)
    assert exc.value.code == "grant_expired"
    view = f.core.analysis(f.session, f.chat_id, request_id="after")
    assert view["incomplete_reason"] == view["evidence_budget"]["state"] == "grant_expired"
    f.submit(continuation(f, "next"))
    assert len(rows(f, "tool_grants")) == 2
    assert f.core.analysis(f.session, f.chat_id, request_id="fresh")["incomplete_reason"] is None


def test_session_exhaustion_analysis_and_later_submission_cannot_issue(tmp_path):
    f = scene(tmp_path)
    f.core._model_status = lambda _: status(f, 8192)
    f.submit(start(f.state.target_id))
    for i in range(25):
        try:
            invoke(f, f"{i:032x}")
        except ToolAccessError as exc:
            assert exc.code == "session_budget_exhausted"
            break
    else:
        pytest.fail("expected a real session byte refusal")
    view = f.core.analysis(f.session, f.chat_id, request_id="closed")
    assert view["incomplete_reason"] == view["evidence_budget"]["state"] == "session_budget_exhausted"
    f.submit(continuation(f, "explicit-next"))
    assert len(rows(f, "tool_grants")) == 1
    assert f.runtime.grants[-1] is None
    assert f.core.analysis(f.session, f.chat_id, request_id="still-closed")["incomplete_reason"] == "session_budget_exhausted"
