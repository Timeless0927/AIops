"""Synthetic persisted events through query/view/signed client to real Chat analysis."""
import base64

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.contracts.dsh import signature_payload, validate
from apps.aiops_dsh_runtime.service import RuntimeService
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeClient, DshRuntimeError
from apps.aiops_k8s_gateway.tool_access import ToolAccessError
from test_dsh_runtime_change_planning_projection import HistoryHost
from test_dsh_runtime_service import DIGEST
from test_dsh_runtime_stop_reason import publish, turn
from test_gateway_dsh_budget import invoke, status
from test_gateway_dsh_chat import start
from test_gateway_dsh_runtime_client import Opener
from test_gateway_dsh_tool_access import scene


@pytest.mark.parametrize("reason,expected", [
    ({"kind": "blocked"}, "turn_blocked"),
    ({"kind": "max-tokens"}, "max_tokens"),
    ({"kind": "error", "error": {"code": "CONTEXT_WINDOW_EXCEEDED"}}, "context_window_exceeded"),
    ({"kind": "error", "error": {"code": "UNKNOWN", "message": "CONTEXT_WINDOW_EXCEEDED"}}, None),
])
def test_event_to_signed_client_to_chat_analysis(tmp_path, reason, expected):
    f = scene(tmp_path)
    f.submit(start(f.state.target_id))
    native_id = f.runtime.native_ids[-1]
    host = HistoryHost(tmp_path / "host")
    service = RuntimeService(host, verify_profile=lambda: DIGEST)
    service.runtime_epoch = f.runtime.epoch
    events = turn(reason)
    # Associate synthetic persisted input with the actual Gateway submission.
    import json
    envelope = {"aiops_input_v1": True, "operation_id": f.runtime.calls[-1]["operation_id"],
                "model_revision": f.runtime.calls[-1]["model_revision"]}
    events[1]["data"]["content"][0]["text"] = json.dumps(envelope)
    host.set_events(native_id, [{**event, "seq": seq, "time": 0} for seq, event in enumerate(events)])
    key = Ed25519PrivateKey.generate()
    opener = Opener(service.view(native_id))
    client = DshRuntimeClient("https://runtime.test", "gateway-key", key, opener=opener,
                              clock=lambda: 123, nonce=lambda: "0" * 32)
    f.runtime.view = client.view
    try:
        view = f.core.analysis(f.session, f.chat_id, request_id="stopped")
        validate("DshAnalysisView", view)
        assert view["execution"] == "failed" and view["incomplete_reason"] == expected
        request = opener.calls[-1]
        signature = request.get_header("X-aiops-signature")
        key.public_key().verify(base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)),
            signature_payload("GET", request.selector, "123", "0" * 32, f.runtime.epoch, b""))
        assert request.method == "GET" and request.data is None
        opener.value.pop("stop_reason")
        with pytest.raises(DshRuntimeError) as exc:
            client.view(native_id, runtime_epoch=f.runtime.epoch)
        assert exc.value.code == "invalid_runtime_response"
    finally:
        service.close()


@pytest.mark.parametrize("budget", ["budget_exhausted", "session_budget_exhausted", "grant_expired"])
def test_durable_budget_code_has_priority_over_native_stop(tmp_path, budget):
    f = scene(tmp_path)
    f.core._model_status = lambda _: status(f, 8192 if budget == "session_budget_exhausted" else 65536)
    f.submit(start(f.state.target_id))
    if budget == "grant_expired":
        f.state.now[0] += 900
        f.session = f.state.session()
    for n in range(25):
        try:
            invoke(f, f"{n:032x}")
        except ToolAccessError as exc:
            assert exc.code == budget
            break
    else:
        pytest.fail("expected durable Gateway refusal")
    original = f.runtime.view
    for execution in ("failed", "completed", "running"):
        f.runtime.view = lambda *args, **kwargs: {**original(*args, **kwargs), "execution": execution, "stop_reason": "max_tokens"}
        view = f.core.analysis(f.session, f.chat_id, request_id="budget-priority")
        assert view["incomplete_reason"] == budget


def test_no_tool_chat_consumes_stop_and_pending_delivery_clears_old_reason(tmp_path):
    f = scene(tmp_path, enabled=False)
    f.submit(start(f.state.target_id))
    identity = next(iter(f.runtime.states))
    f.runtime.states[identity].update(execution="failed", stop_reason="blocked")
    view = f.core.analysis(f.session, f.chat_id, request_id="without-tools")
    assert view["evidence_budget"] is None and view["incomplete_reason"] == "turn_blocked"
    # A new dispatch with an uncertain receipt may still expose the previous
    # native turn; analysis must keep the new input unknown without its code.
    cursor = view["cursor"]
    from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
    original = f.runtime.submit
    previous_view = f.runtime.view(identity, runtime_epoch=f.runtime.epoch)
    def lost(native_id, payload, **kwargs):
        previous = dict(f.runtime.states[native_id])
        original(native_id, payload, **kwargs)
        f.runtime.states[native_id] = previous
        f.runtime.view = lambda *args, **kwargs: dict(previous_view)
        raise DshRuntimeError("dispatch_uncertain", "Lost response", uncertain=True)
    f.runtime.submit = lost
    from apps.aiops_k8s_gateway.dsh_chat import DshChatError
    with pytest.raises(DshChatError) as exc:
        f.submit({"action": "continue", "content": "continue", "idempotency_key": "new-turn",
                  "expected_cursor": cursor})
    assert exc.value.code == "dispatch_uncertain"
    view = f.core.analysis(f.session, f.chat_id, request_id="pending")
    assert view["execution"] == "unknown" and view["incomplete_reason"] is None


def test_accepted_inbox_input_cannot_inherit_previous_terminal(tmp_path):
    """R1: accepted prompt is durable in inbox before user/message exists."""
    import json
    f = scene(tmp_path / "gateway", enabled=False)
    f.submit(start(f.state.target_id))
    native_id = f.runtime.native_ids[-1]
    host = HistoryHost(tmp_path / "host")
    service = RuntimeService(host, verify_profile=lambda: DIGEST)
    service.runtime_epoch = f.runtime.epoch
    old = turn({"kind": "blocked"})
    old[1]["data"]["content"][0]["text"] = json.dumps({"aiops_input_v1": True,
        "operation_id": f.runtime.calls[-1]["operation_id"], "model_revision": f.runtime.calls[-1]["model_revision"]})
    def put(events):
        host.set_events(native_id, [{**event, "seq": seq, "time": 0} for seq, event in enumerate(events)])
    put(old)
    f.runtime.view = lambda *args, **kwargs: service.view(native_id)
    original = f.runtime.submit
    queued = []
    def accept(identity, payload, **kwargs):
        receipt = original(identity, payload, **kwargs)
        message = {"id": "queued-message", "role": "user", "source": {"kind": "user"}, "content": [
            {"type": "text", "text": json.dumps({"aiops_input_v1": True,
             "operation_id": payload["operation_id"], "model_revision": payload["model_revision"]})}]}
        queued.append({"type": "agent/inbox/spliced", "data": {"target": "next-turn", "start": 0, "inserted": [message]}})
        put(old + queued)
        return receipt
    try:
        before = f.core.analysis(f.session, f.chat_id, request_id="old")
        f.runtime.submit = accept
        receipt, _ = f.submit({"action": "continue", "content": "continue", "idempotency_key": "queued",
                              "expected_cursor": before["cursor"]})
        raw = service.view(native_id)
        view = f.core.analysis(f.session, f.chat_id, request_id="queued")
        assert view["latest_submission"]["admission"] == "submitted"
        assert (raw["execution"], raw["stop_reason"], raw["input_operation_id"]) == ("unknown", None, receipt["input_id"])
        assert (view["execution"], view["incomplete_reason"]) == ("unknown", None)
        # An explicit cancellation removes pending input. The native view may
        # again describe the old turn, but it cannot complete the new receipt.
        put(old + queued + [{"type": "agent/inbox/spliced", "data": {"target": "next-turn", "start": 0,
            "removedCount": 1, "inserted": [], "outcome": "canceled"}}])
        view = f.core.analysis(f.session, f.chat_id, request_id="canceled")
        assert (view["execution"], view["incomplete_reason"]) == ("unknown", None)
        # The exact new input may also be claimed then rejected by pre-step,
        # before user/message. Its own blocked reason must remain visible.
        put(old + queued + [{"type": "turn/start", "data": {"turn": 2}},
            {"type": "agent/inbox/spliced", "data": {"target": "next-turn", "start": 0,
             "removedCount": 1, "inserted": []}},
            {"type": "turn/end", "data": {"turn": 2, "reason": {"kind": "blocked"}}}])
        raw = service.view(native_id)
        view = f.core.analysis(f.session, f.chat_id, request_id="new-blocked")
        assert raw["input_operation_id"] == receipt["input_id"]
        assert (view["execution"], view["incomplete_reason"]) == ("failed", "turn_blocked")
    finally:
        service.close()
