"""Pure public input preparation rules; no runtime, DB, child or model I/O."""
import copy
import json
from types import SimpleNamespace

import pytest
from image_input_fixtures import image_attachment
from test_dsh_runtime_change_planning_service import planning_input
from test_dsh_runtime_service import DIGEST, input_for

from aiops.contracts.dsh import canonical_json, encode_cursor
from apps.aiops_dsh_runtime.input_preparation import (
    InputPreparationError,
    prepare_native_input,
    validate_input,
)

EPOCH = "controlled-epoch"


def value_for(kind):
    service = SimpleNamespace(runtime_epoch=EPOCH)
    if kind == "planning":
        return planning_input(service)
    value = input_for(service)
    if kind in {"text", "image"}:
        value.update(purpose="chat", facts=[], attachments=[image_attachment()] if kind == "image" else [])
    return value


@pytest.mark.parametrize("kind", ["investigation", "text", "image", "planning"])
def test_validated_request_freezes_identity_and_prepares_exact_native_content(kind):
    value = value_for(kind)
    expected = copy.deepcopy(value)
    request = validate_input(value)
    digest = request.digest("native-1")
    value["capacity_class"], value["operation_id"] = "alert", "changed"
    assert request.value == expected and request.digest("native-1") == digest
    assert request.digest("native-2") != digest
    prepared = prepare_native_input(request, "native-1", {"execution": "not_started", "last_seq": -1},
                                    runtime_epoch=EPOCH, image_input_supported=True)
    envelope = json.loads(prepared.prompt)
    for key in ("operation_id", "model_revision", "runtime_epoch", "profile_digest", "capacity_class"):
        assert envelope[key] == expected[key]
    assert envelope["aiops_input_v1"] is True and prepared.before_seq == -1
    assert prepared.required_images == int(kind == "image")
    if kind == "image":
        attachment = expected["attachments"][0]
        assert prepared.images == [{"type": "image", "data": attachment["data"], "mimeType": attachment["content_type"]}]
        assert "data" not in envelope["untrusted_attachments"][0]
    else:
        assert prepared.images == []
    if kind == "planning":
        assert envelope["planning"] == expected["planning"]
        assert envelope["input_digest"] == expected["input_digest"]


@pytest.mark.parametrize("failure", ["class", "planning_grant", "planning_budget", "planning_digest"])
def test_invalid_request_keeps_existing_status_and_code(failure):
    value = value_for("planning" if failure.startswith("planning") else "text")
    kwargs = {}
    if failure == "class":
        del value["capacity_class"]
    elif failure == "planning_grant":
        kwargs["tool_grant"] = {}
    elif failure == "planning_budget":
        value["planning"]["context"] = "x" * (160 * 1024)
    else:
        value["input_digest"] = "b" * 64
    with pytest.raises(InputPreparationError) as rejected:
        validate_input(value, **kwargs)
    assert (rejected.value.status, rejected.value.code) == (
        (413, "planning_input_too_large") if failure == "planning_budget" else (400, "invalid_request"))


@pytest.mark.parametrize("failure,code", [("digest", "invalid_request"), ("model", "image_input_unsupported"),
    ("offloaded", "image_delivery_incomplete"), ("cursor", "stale_cursor"), ("active", "input_in_progress")])
def test_image_integrity_and_continuation_guards_are_preserved(failure, code):
    value = value_for("image")
    state = {"execution": "completed", "last_seq": 10, "image_count": 1}
    value.update(action="continue", expected_cursor=encode_cursor("native-1", EPOCH, 9 if failure == "cursor" else 10))
    if failure == "digest":
        value["attachments"][0]["sha256"] = "b" * 64
    if failure == "offloaded":
        state["image_offloaded"] = True
    if failure == "active":
        state["execution"] = "running"
    with pytest.raises(InputPreparationError) as rejected:
        prepare_native_input(validate_input(value), "native-1", state,
                             runtime_epoch=EPOCH, image_input_supported=failure != "model")
    assert rejected.value.code == code
    assert rejected.value.status == (400 if failure == "digest" else 409)


def test_continue_preserves_prior_image_count_and_request_digest():
    value = value_for("image")
    value.update(action="continue", expected_cursor=encode_cursor("native-1", EPOCH, 10))
    request = validate_input(value)
    prepared = prepare_native_input(request, "native-1", {"execution": "completed", "last_seq": 10, "image_count": 1},
                                    runtime_epoch=EPOCH, image_input_supported=True)
    assert prepared.before_seq == 10 and prepared.required_images == 2
    assert json.loads(prepared.prompt)["profile_digest"] == DIGEST
    import hashlib
    assert request.digest("native-1") == hashlib.sha256(canonical_json({"native_id": "native-1", "input": value})).hexdigest()
