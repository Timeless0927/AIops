"""Gateway + actual runtime single-slot service and its exact result contract."""
import hashlib
import io
import json
from urllib import error

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.contracts.dsh import canonical_json
from aiops.contracts.dsh_change_planning import MAX_PLANNING_OUTPUT_BYTES
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeClient, DshRuntimeError
from apps.aiops_dsh_runtime.service import RuntimeErrorResponse
from change_planning_fixtures import command_count, draft, setup
from test_dsh_runtime_change_planning_service import PlanningNative, runtime
from test_gateway_dsh_runtime_client import Opener


class RuntimeBoundary:
    digest, revision = "a"*64, "revision-1"

    def __init__(self,service):
        self.service=service

    @property
    def epoch(self):
        return self.service.runtime_epoch

    def health(self,**kwargs):
        return self.service.health()

    def submit(self,native_id,payload):
        try:
            return self.service.submit(native_id,payload)[1]
        except RuntimeErrorResponse as exc:
            raise DshRuntimeError(exc.code,"controlled runtime rejection",uncertain=exc.code=="dispatch_uncertain") from exc

    def change_plan_result(self,native_id,**kwargs):
        return self.service.change_plan_result(native_id)


@pytest.mark.parametrize("oversize",[False,True])
def test_large_exact_terminal_frees_slot_and_gateway_can_accept_next_explicit_request(tmp_path,monkeypatch,oversize):
    scene=setup(tmp_path,monkeypatch)
    answer=draft(value="/srv/aiops/native/literal/"+"aB0+"*(MAX_PLANNING_OUTPUT_BYTES//4+1 if oversize else 5000))
    answer["plan"]["changes"][0]["payload"][0]["path"]="/metadata/annotations/example.com~1literal"
    native=PlanningNative(canonical_json(answer).decode())
    service,provider_results=runtime(native)
    boundary=RuntimeBoundary(service)
    scene.runtime=scene.core.runtime=boundary
    scene.core.model_status=lambda _: {"readiness":"ready","configuration_revision":boundary.revision,
        "runtime":{"state":"ready","active_model_revision":boundary.revision,"runtime_epoch":boundary.epoch}}
    try:
        _,first,_=scene.submit()
        assert scene.item(first)["planning"]["execution"]=="running"
        native.release.set()
        assert service.drain(2)
        scene.core.reconcile_due()
        first_item=scene.item(first)
        if oversize:
            assert first_item["planning"]["error_code"]=="planning_result_too_large"
            assert first_item["planning"]["allowed_actions"]==["retry"] and command_count(scene)==0
        else:
            assert first_item["active_revision"]["plan"]==answer["plan"] and command_count(scene)==1
        native.text='{"status":"needs_input","question":"Which stable revision?"}'
        _,second,_=scene.submit("independent-create")
        assert service.drain(2)
        scene.core.reconcile_due()
        assert scene.item(second)["status"]=="needs_input"
        assert len(native.prompts)==2 and len(provider_results)==2
    finally:
        service.close()


def test_client_planning_budget_is_specific_and_preserves_exact_signed_result():
    # Control characters require six wire bytes each; this valid exact result exceeds 1MiB.
    text="\x01"*200000
    view={"capacity_class":"interactive","native_id":"planning-native","runtime_epoch":"read-epoch","input_operation_id":"attempt-1",
        "model_revision":"model-1","input_runtime_epoch":"original-epoch","input_profile_digest":"a"*64,"input_digest":"b"*64,
        "input_seq":1,"turn_start_seq":0,"turn_end_seq":3,"execution":"completed","tool_activity":"none","error_code":None,
        "output":{"text":text,"sha256":hashlib.sha256(text.encode()).hexdigest(),"utf8_bytes":len(text.encode())}}
    opener=Opener(view)
    client=DshRuntimeClient("https://runtime.test","gateway-key",Ed25519PrivateKey.generate(),opener=opener)
    assert len(canonical_json(view))>1024*1024
    assert client.change_plan_result("planning-native",runtime_epoch="read-epoch")==view
    assert opener.calls[0].selector.endswith("/change-plan-result") and opener.calls[0].method=="GET"
    assert opener.calls[0].get_header("X-aiops-runtime-epoch")=="read-epoch"
    # Existing public history remains at its old transport budget.
    with pytest.raises(DshRuntimeError):
        client.history("planning-native",runtime_epoch="read-epoch")
    body={"error":{"code":"planning_result_too_large","message":"bounded failure"}}
    opener.value=error.HTTPError("https://runtime.test",413,"too large",{},io.BytesIO(canonical_json(body)))
    with pytest.raises(DshRuntimeError) as bounded:
        client.change_plan_result("planning-native",runtime_epoch="read-epoch")
    assert bounded.value.code=="planning_result_too_large" and not bounded.value.uncertain
