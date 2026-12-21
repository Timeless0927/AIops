"""Callback input/grant association through public seams, without native execution."""
import pytest

from aiops.contracts.dsh import DshContractError, validate
from apps.aiops_dsh_runtime.tool_gate import Admission, Rejection, ToolCallGate
from apps.aiops_dsh_runtime.tool_proxy import ToolProxy
from apps.aiops_k8s_gateway.tool_access import ToolAccessError
from test_dsh_runtime_tool_proxy import grant, notification
from test_dsh_tool_proxy_contract import request
from test_dsh_tool_proxy_lifecycle import Callback, Client
from tool_access_fixtures import query_count, rows, tool_state


@pytest.mark.parametrize("value", [None, "", 1, True, "x" * 201])
def test_callback_operation_is_required_and_strict(value):
    call = request()
    call["input_operation_id"] = value
    with pytest.raises(DshContractError):
        validate("DshToolCallRequest", call)
    del call["input_operation_id"]
    with pytest.raises(DshContractError):
        validate("DshToolCallRequest", call)


def test_gate_uses_only_parent_input_and_freezes_existing_admissions():
    ids = iter(range(10))
    gate = ToolCallGate(request_id_factory=lambda: f"{next(ids):032x}")
    gate.bind("native-1", grant(), input_operation_id="parent-A")
    first = gate.admit(notification(callId="parent-B", args={"input_operation_id": "parent-B"}), now=0)
    assert isinstance(first, Admission)
    assert first.call["input_operation_id"] == "parent-A"
    assert first.call["tool_call_id"] == "parent-B"
    assert gate.admit(notification(input_operation_id="parent-B"), now=0) == Rejection("invalid_request")
    gate.bind("native-1", grant(capability="B" * 43), input_operation_id="parent-B")
    second = gate.admit(notification(callId="parent-A"), now=0)
    assert isinstance(second, Admission) and second.call["input_operation_id"] == "parent-B"
    assert first.call["input_operation_id"] == "parent-A" and first.call["capability"] == "A" * 43


@pytest.mark.parametrize("value", [None, "", 1, True, "x" * 201])
def test_invalid_parent_binding_revokes_the_previous_gate(value):
    gate = ToolCallGate(request_id_factory=lambda: "1" * 32)
    gate.bind("native-1", grant(), input_operation_id="parent-A")
    with pytest.raises(ValueError):
        gate.bind("native-1", grant(), input_operation_id=value)
    assert gate.admit(notification(), now=0) == Rejection("capability_denied")


def test_proxy_freezes_parent_input_and_original_epoch_for_each_callback(tmp_path):
    epoch = ["epoch-A"]
    callback, client = Callback(), Client()
    ids = iter(range(10))
    proxy = ToolProxy(ToolCallGate(request_id_factory=lambda: f"{next(ids):032x}"), callback,
        response_dir=tmp_path / "responses", runtime_epoch=lambda: epoch[0], clock=lambda: 0)
    proxy.patch()
    proxy.attach(client)
    try:
        proxy.bind("native-1", grant(), input_operation_id="parent-A")
        epoch[0] = "epoch-B"
        client.send(notification())
        first, signed_epoch = callback.calls.get(timeout=1)
        assert first.call["input_operation_id"] == "parent-A" and signed_epoch == "epoch-A"
        proxy.bind("native-1", grant(capability="B" * 43), input_operation_id="parent-B")
        client.send(notification(requestId="2" * 32))
        second, signed_epoch = callback.calls.get(timeout=1)
        assert second.call["input_operation_id"] == "parent-B" and signed_epoch == "epoch-B"
        assert first.call["input_operation_id"] == "parent-A"
        # These are controlled parent frames, not a claim of rc2 late-notification attribution.
        binding = (tmp_path / "tool-binding.json").read_text()
        assert "parent-A" not in binding and "parent-B" not in binding
    finally:
        callback.release.set()
        proxy.detach()


def test_gateway_missing_or_other_input_never_dispatches(tmp_path):
    f = tool_state(tmp_path)
    for operation, code in ((None, "invalid_request"), ("other-input", "capability_denied")):
        call = f.call()
        if operation is None:
            call.pop("input_operation_id", None)
        else:
            call["input_operation_id"] = operation
        with pytest.raises(ToolAccessError) as denied:
            f.invoke(call)
        assert denied.value.code == code
        assert query_count(f) == 0 and rows(f, "tool_fact_payloads") == []
    assert rows(f, "tool_grants")[0]["calls_used"] == 0


@pytest.mark.parametrize("stage", [1, 2, 3])
@pytest.mark.parametrize("field", ["input_operation_id", "native_id", "runtime_epoch"])
def test_gateway_rechecks_input_native_and_epoch_at_all_three_stages(tmp_path, stage, field):
    f = tool_state(tmp_path)
    call = f.call()
    def change(number):
        if number == stage:
            if field == "runtime_epoch":
                f.health["runtime_epoch"] = "other-epoch"
            else:
                call[field] = "other-input" if field == "input_operation_id" else "other-native"
    f.before_stage = change
    with pytest.raises(ToolAccessError) as denied:
        f.invoke(call)
    assert denied.value.code == ("result_withheld" if stage == 3 else
                                 "stale_epoch" if field == "runtime_epoch" else "capability_denied")
    assert query_count(f) == (1 if stage == 3 else 0)
    assert rows(f, "tool_fact_payloads") == []
    if stage == 3:
        assert rows(f, "tool_calls")[0]["state"] == "withheld"
