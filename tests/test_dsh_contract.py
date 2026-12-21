"""Shared dsh producer/consumer contract and signing vectors."""

from test_dsh_tool_proxy_contract import fact_context
import hashlib
import copy
import json
from pathlib import Path

import jsonschema
import pytest

from aiops.contracts.dsh import (
    SCHEMAS, DshContractError, canonical_json, decode_cursor, encode_cursor,
    signature_payload, validate,
)


@pytest.mark.parametrize('schema,value', [
    ({'type': 'array', 'items': {'type': 'integer'}}, [1, 2]),
    ({'type': 'array'}, [1, 'free', {'nested': True}]),
    ({'type': 'array', 'items': {'type': 'array', 'items': {'type': 'integer'}}}, [[1], [2, 3]]),
    ({'enum': [1]}, 1), ({'const': {'flag': True}}, {'flag': True}),
    ({'oneOf': [{'type': 'array'}, {'type': 'string'}], 'maxItems': 1}, [1]),
])
def test_registered_schema_valid_arrays_and_json_values(schema, value):
    from aiops.contracts.dsh import validate_json_value
    assert validate_json_value(schema, value) is value


@pytest.mark.parametrize('schema,value', [
    ({'type': 'array', 'items': {'type': 'integer'}}, [True]),
    ({'type': 'array', 'items': {'type': 'integer'}}, ['private']),
    ({'type': 'array', 'maxItems': 1}, [1, 2]),
    ({'type': 'array', 'items': {'type': 'array', 'items': {'type': 'integer'}}}, [[1], ['bad']]),
    ({'enum': [1]}, True), ({'enum': [True]}, 1), ({'const': 1}, True),
    ({'enum': [{'flag': True}]}, {'flag': 1}), ({'const': [1]}, [True]),
    ({'oneOf': [{'type': 'array'}, {'type': 'string'}], 'maxItems': 1}, [1, 2]),
    ({'type': 'number'}, float('nan')),
])
def test_registered_schema_rejects_bad_elements_limits_and_bool_integer(schema, value):
    from aiops.contracts.dsh import validate_json_value
    with pytest.raises(DshContractError, match='^Invalid JSON value$'):
        validate_json_value(schema, value)


def test_signing_bytes_preserve_raw_query_and_have_no_trailing_newline():
    body = b'{"content":"test"}'
    expected = "POST\n/internal/v1/sessions/a/inputs?x=%2F\n123\n0123456789abcdef\nepoch-1\n" + hashlib.sha256(body).hexdigest()
    assert signature_payload("POST", "/internal/v1/sessions/a/inputs?x=%2F", "123", "0123456789abcdef", "epoch-1", body) == expected.encode()
    assert canonical_json({"z": 1, "a": "中文"}) == '{"a":"中文","z":1}'.encode()


def test_cursor_is_bound_to_session_and_epoch_and_requires_integer_sequence():
    cursor = encode_cursor("native-A", "epoch-1", -1)
    assert decode_cursor(cursor, native_id="native-A", runtime_epoch="epoch-1")["seq"] == -1
    for kwargs in ({"native_id": "native-B"}, {"runtime_epoch": "epoch-2"}):
        with pytest.raises(DshContractError):
            decode_cursor(cursor, **kwargs)
    for invalid in (True, -2, 1.5):
        with pytest.raises(DshContractError):
            encode_cursor("native-A", "epoch-1", invalid)


def test_input_shapes_reject_cross_action_fields_and_self_reported_identity():
    value = {"action": "continue", "content": "继续", "idempotency_key": "key", "expected_cursor": "cursor"}
    assert validate("DshInput", value) == value
    for extra in ({"actor_id": "A"}, {"native_id": "forged"}, {"deployment_target_id": "other"}, {"query_type": "shell"}):
        with pytest.raises(DshContractError):
            validate("DshInput", {**value, **extra})
    start = {"action": "start", "content": "分析", "idempotency_key": "key", "deployment_target_id": "target"}
    assert validate("DshInput", start) == start
    assert validate("DshInput", {**start, "query_type": "k8s.deployment_status.v1"})
    for query in (None, "shell", ""):
        with pytest.raises(DshContractError):
            validate("DshInput", {**start, "query_type": query})


def test_openapi_uses_shared_dtos_and_preserves_plugin_center_contract():
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    for name, schema in SCHEMAS.items():
        assert spec["components"]["schemas"][name] == schema
        jsonschema.Draft202012Validator.check_schema(schema)
    assert "/api/v1/admin/dsh-plugins/{id}/approve" in spec["paths"]
    assert "DshPluginApprovalRequest" in spec["components"]["schemas"]


@pytest.mark.parametrize("entry", ["DshToolCallResult", "DshToolResultPackage", "DshAcceptedFact", "DshFactsResponse"])
def test_generic_fact_semantics_apply_at_each_nested_boundary(entry):
    from aiops.contracts.dsh_tool_provider import MAX_TOOL_FACT_BYTES
    from dsh_tool_contract_fixtures import tool_fact, fact_display
    from test_dsh_runtime_service import fact as read_fact

    def envelope(fact):
        if entry == "DshToolCallResult":
            return {"status": "fetched", "request_id": "1" * 32, "tool_call_id": "call",
                    "fact": fact, "budget": {"calls_remaining": 1, "result_bytes_remaining": 65536}}
        if entry == "DshAcceptedFact":
            return {"tool_revision": tool_fact()["tool_revision"], "fact": fact, "display": fact_display()}
        if entry == "DshFactsResponse":
            facts = [{"tool_revision": tool_fact()["tool_revision"], "fact": fact, "display": fact_display()}]
            return {"request_id": "request", "facts": facts, "fact_context": fact_context(facts)}
        return {"aiops_tool_result_v1": True, "fact_id": fact["fact_id"], "fact": fact}

    generic = tool_fact()
    assert validate(entry, envelope(generic)) == envelope(generic)
    # The generic cap is 64 KiB; the unchanged prefetch cap remains 32 KiB.
    generic["data"] = {"text": ""}
    remaining = MAX_TOOL_FACT_BYTES - len(canonical_json(generic))
    generic["data"]["text"] = "中" * (remaining // 3) + "a" * (remaining % 3)
    assert len(canonical_json(generic)) == MAX_TOOL_FACT_BYTES
    validate(entry, envelope(generic))
    oversized = copy.deepcopy(generic)
    oversized["data"]["text"] += "a"
    invalid_time = {**tool_fact(), "observed_at": "private-invalid-time"}
    bad_source = tool_fact()
    bad_source["source"]["verification_digest"] = "private-invalid-digest"
    recursive = tool_fact()
    recursive["data"]["cycle"] = recursive["data"]
    for invalid in (oversized, invalid_time, bad_source, read_fact(), recursive,
                    {**tool_fact(), "data": {"value": float("nan")}}):
        with pytest.raises(DshContractError) as error:
            validate(entry, envelope(invalid))
        assert str(error.value) == f"Invalid {entry}"


def test_native_message_shape_and_encoded_limit_do_not_expand_fact_input():
    from aiops.contracts.dsh import MAX_MESSAGE_INPUT_BYTES
    from test_dsh_runtime_service import fact

    value = {"capacity_class": "interactive", "purpose": "chat", "operation_id": "input", "model_revision": "revision", "action": "start",
             "content": "Read uploaded text", "facts": [], "attachments": [], "expected_cursor": None,
             "runtime_epoch": "epoch", "profile_digest": "a" * 64}
    assert validate("DshRuntimeInput", value) == value
    for extra in ({"facts": [fact()]}, {"attachments": [{"path": "/etc/passwd"}]},
                  {"image_input_supported": True}, {"expected_cursor": "unexpected"}):
        with pytest.raises(DshContractError):
            validate("DshRuntimeInput", {**value, **extra})
    text = {"kind": "text", "attachment_id": "file", "filename": "log.txt", "content_type": "text/plain",
            "sha256": "b" * 64, "text": "\x01" * (1024 * 1024)}
    assert len(canonical_json({**value, "attachments": [text, text]})) > MAX_MESSAGE_INPUT_BYTES
    with pytest.raises(DshContractError):
        validate("DshRuntimeInput", {**value, "attachments": [text, text]})


def test_health_tool_proxy_state_is_required_and_independent_of_model_ready():
    health = {"ready": True, "runtime_epoch": "epoch", "profile_digest": "a" * 64}
    for state in ("alive", "stopped", "disabled"):
        assert validate("DshRuntimeHealth", {**health, "tool_proxy": state})["ready"] is True
    for invalid in (health, {**health, "tool_proxy": "unknown"}, {**health, "tool_proxy": False}):
        with pytest.raises(DshContractError):
            validate("DshRuntimeHealth", invalid)


@pytest.mark.parametrize("purpose", [None, "investigation"])
@pytest.mark.parametrize("fact_count", [0, 1])
def test_non_message_start_accepts_zero_or_one_fact_through_real_submit(purpose, fact_count):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeClient
    from test_gateway_dsh_runtime_client import Opener
    from test_dsh_runtime_service import fact

    payload = {"capacity_class": "interactive", "operation_id": "input", "model_revision": "model", "action": "start",
               "content": "分析", "facts": [fact()] * fact_count, "expected_cursor": None,
               "runtime_epoch": "epoch", "profile_digest": "a" * 64}
    if purpose is not None:
        payload["purpose"] = purpose
    receipt = {"operation_id": "input", "native_id": "native", "runtime_epoch": "epoch",
               "accepted": True, "model_revision": "model", "capacity_class": "interactive"}
    opener = Opener(receipt)
    client = DshRuntimeClient("https://runtime.test", "test", Ed25519PrivateKey.from_private_bytes(b"x" * 32),
                              opener=opener, clock=lambda: 123, nonce=lambda: "0" * 32)
    assert client.submit("native", payload) == receipt
    assert len(opener.calls) == 1 and json.loads(opener.calls[0].data) == payload
    for extra in ({"facts": [fact(), fact()]}, {"expected_cursor": "unexpected"},
                  {"facts": [None]}, {"action": "continue"}):
        with pytest.raises(DshContractError):
            client.submit("native", {**payload, **extra})
    assert len(opener.calls) == 1


def test_resource_target_and_type_views_are_strict_and_do_not_require_k8s_identity():
    target = {"target_id": "target", "resource_type": "synthetic.netdevice@1",
              "identity": {"site": "lab", "hostname": "switch"}, "environment": "test",
              "service_id": "service", "team_id": "team",
              "context": {"team_name": "Team", "service_name": "Service"}}
    assert validate("DshResourceTarget", target) == target
    for extra in ({"native_id": "forged"}, {"environment": "production"}, {"identity": {"hostname": None}},
                  {"context": {**target["context"], "actor_id": "forged"}}):
        with pytest.raises(DshContractError):
            validate("DshResourceTarget", {**target, **extra})
    view = {"type_revision": "synthetic.netdevice@1", "location": "provider", "identity_key": ["site", "hostname"],
            "display": {"label": "Device", "icon": "network", "category": "network",
                        "title": "{identity.hostname}", "subtitle": "{service_name}",
                        "list_fields": [], "detail_fields": [{"field": "environment", "label": "环境", "format": "badge"}]}}
    assert validate("DshResourceTypeView", view) == view
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    openapi_view = jsonschema.Draft202012Validator(spec["components"]["schemas"]["DshResourceTypeView"])
    for keys in (["site", "hostname"], ["hostname", "site"]):
        candidate = {**view, "identity_key": list(keys)}
        assert validate("DshResourceTypeView", candidate)["identity_key"] == keys
        openapi_view.validate(candidate)
    for keys in ([], ["site", "site"], ["site", "hostname", "site"], [""], ["site", None], ["site", 1], [True]):
        candidate = {**view, "identity_key": keys}
        with pytest.raises(DshContractError):
            validate("DshResourceTypeView", candidate)
        with pytest.raises(jsonschema.ValidationError):
            openapi_view.validate(candidate)
    for extra in ({"state": "enabled"}, {"location": "host"},
                  {"display": {**view["display"], "script": "bad"}}):
        with pytest.raises(DshContractError):
            validate("DshResourceTypeView", {**view, **extra})


@pytest.mark.parametrize("reason", [None, "blocked", "context_window_exceeded", "max_tokens"])
def test_runtime_stop_reason_is_required_closed_and_openapi_synchronized(reason):
    value = {"native_id": "native-1", "runtime_epoch": "epoch", "profile_digest": "a" * 64,
             "capacity_class": None, "input_runtime_epoch": None, "input_profile_digest": None,
             "model_revision": None, "execution": "failed", "cursor": encode_cursor("native-1", "epoch", 2),
             "stop_reason": reason}
    validate("DshRuntimeView", value)
    del value["stop_reason"]
    with pytest.raises(DshContractError):
        validate("DshRuntimeView", value)
    value["stop_reason"] = "CONTEXT_WINDOW_EXCEEDED"
    with pytest.raises(DshContractError):
        validate("DshRuntimeView", value)


@pytest.mark.parametrize("timestamp", ["2026-10-30T12:00:00Z", "2026-10-30T12:00:00.123456789Z",
                                      "2026-10-30T12:00:00.123456789+08:00",
                                      "2026-11-01T12:00:00.123456789012345678-05:30"])
def test_optional_created_at_fields_preserve_original_precision_through_generic_results(timestamp):
    from dsh_tool_contract_fixtures import tool_fact, fact_display
    from test_dsh_runtime_service import fact as read_fact

    generic = {**tool_fact(), "deployment_created_at": timestamp}
    assert validate("DshToolFact", generic)["deployment_created_at"] == timestamp
    assert validate("DshAcceptedFact", {"tool_revision": generic["tool_revision"], "fact": generic, "display": fact_display()})["fact"] == generic
    read = read_fact()
    read["data"]["created_at"] = timestamp
    assert validate("DshReadFact", read)["data"]["created_at"] == timestamp
    for invalid in (None, 123, "2026-10-30T12:00:00", "2026-02-30T12:00:00Z"):
        with pytest.raises(DshContractError):
            validate("DshToolFact", {**generic, "deployment_created_at": invalid})
        with pytest.raises(DshContractError):
            validate("DshReadFact", {**read, "data": {**read["data"], "created_at": invalid}})


def test_e_receipts_and_legacy_terminal_require_explicit_generation_and_read_only_shape():
    from aiops.contracts.dsh import SCHEMAS
    from aiops.contracts.dsh_investigation import PRODUCER_DIGEST
    receipt = dict(input_id='input',investigation_id='investigation',action='start',admission='submitted',error_code=None,
        expected_result_schema='investigation.v1',evidence_generation='gateway_attempt_v1',producer_digest=PRODUCER_DIGEST,publication='pending')
    assert validate('DshInvestigationSubmission',receipt) == receipt
    for field in ('expected_result_schema','evidence_generation','producer_digest','publication'):
        with pytest.raises(DshContractError):
            validate('DshInvestigationSubmission',{key:value for key,value in receipt.items() if key!=field})
    with pytest.raises(DshContractError):
        validate('DshInvestigationSubmission',{**receipt,'evidence_generation':'model_evidence'})
    legacy = dict(input_id='old',execution='completed',publication='withheld_legacy_cutover',reason='legacy_result_withheld',
        proof_digest='a'*64,result_text='未发布的模型原文',text_unavailable_reason=None)
    assert validate('DshInvestigationLegacyTerminal',legacy) == legacy
    for forged in ({'evidence_steps':[]},{'recommended_actions':[]},{'result_text':'x'*16385}):
        with pytest.raises(DshContractError):
            validate('DshInvestigationLegacyTerminal',{**legacy,**forged})
    assert SCHEMAS['DshInvestigationAnalysis']['properties']['legacy_terminal']['oneOf'][0] == {
        '$ref':'#/components/schemas/DshInvestigationLegacyTerminal'}


def test_x1_result_v2_requires_explicit_nullable_reference_and_forbids_v1_fallback():
    from aiops.contracts.dsh_investigation import OUTPUT_INSTRUCTION, EXPECTED_RESULT_SCHEMA, PRODUCER_DIGEST
    import hashlib
    assert EXPECTED_RESULT_SCHEMA == 'investigation.v2' and 'investigation.v1' not in OUTPUT_INSTRUCTION
    assert hashlib.sha256(OUTPUT_INSTRUCTION.encode()).hexdigest() == PRODUCER_DIGEST
    from apps.aiops_k8s_gateway.dsh_investigation_producers import known_descriptor
    descriptor = known_descriptor(PRODUCER_DIGEST)
    assert descriptor['prompt'].encode() == OUTPUT_INSTRUCTION.encode()
    assert descriptor['schemas'] == {name: SCHEMAS[name] for name in ('DshInvestigationResult', 'DshActionReference')}
    assert descriptor['transport'] == 'final_text' and descriptor['repair']['max_attempts'] == 0
    recommendation = dict(summary='Guidance',change_intent='controlled_restart',fact_refs=['fact'],safeguards=['Check'])
    result = dict(schema_version='investigation.v2',summary='Summary',fact_refs=['fact'],findings=[],
                  recommendations=[{**recommendation,'action_reference':None}],next_verification=[])
    assert validate('DshInvestigationResult',result) == result
    reference = dict(action_revision='x1_restart@1',arguments={})
    assert validate('DshInvestigationResult',{**result,'recommendations':[{**recommendation,'action_reference':reference}]})
    for value in ({**result,'schema_version':'investigation.v1'}, {**result,'recommendations':[recommendation]},
                  {**result,'recommendations':[{**recommendation,'action_reference':{**reference,'target':'forged'}}]},
                  {**result,'recommendations':[{**recommendation,'action_reference':{**reference,'arguments':[]}}]},
                  {**result,'recommendations':[{**recommendation,'action_reference':{**reference,'action_revision':'x1_restart@01'}}]}):
        with pytest.raises(DshContractError):
            validate('DshInvestigationResult',value)


@pytest.mark.parametrize("name,value", [
    ("DshAnalysisView", {"chat_session_id": "chat", "engine": "dsh", "model_revision": None,
        "resource_target": None, "execution": "not_started", "cursor": None,
        "profile_digest": None, "evidence_budget": None, "incomplete_reason": None}),
    ("DshInvestigationAnalysis", {"investigation_id": "investigation", "applicable": False,
        "engine": "diagnosis", "start_policy": None, "execution": "not_started", "cursor": None,
        "resource_target": None, "latest_submission": None, "allowed_actions": [],
        "error_code": None, "result_projected": False, "legacy_terminal": None}),
])
def test_analysis_contract_accepts_real_nullable_target_and_rejects_retired_projection(name, value):
    assert validate(name, value) == value
    with pytest.raises(DshContractError):
        validate(name, {**value, "target": None})
