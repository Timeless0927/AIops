"""Boundary values accepted by both tool-proxy processes."""
import copy
import json
from pathlib import Path

import jsonschema
import pytest

from aiops.contracts.dsh import DshContractError, SCHEMAS, canonical_json, validate
from aiops.contracts.dsh_tool_proxy import (
    ERRORS, MAX_TOOL_REQUEST_BYTES, TOOL_K8S_DEPLOYMENT_STATUS, TOOL_RESULT_MARKER,
)
from dsh_tool_contract_fixtures import tool_fact as fact, skill, fact_display


def observability_fact(query_type="prometheus.metric.v1"):
    time = "2026-10-30T12:00:00.123456789+08:00"
    window = {"start": "2026-10-30T03:00:00Z", "end": time}
    data = {"metric": "pod_ready", "unit": "0/1", "window": {**window, "step_seconds": 60},
            "series": [{"pod": "checkout-0", "first": [1, 0], "last": [2, 1], "sample_count": 2}],
            "series_count": 1, "omitted_series": 0}
    if query_type == "loki.logs.v1":
        data = {"window": window, "lines": [{"ts": time, "pod": "checkout-0", "container": "app", "line": "error"}],
                "effective_limit": 20, "returned_by_backend": 1, "limit_reached": False,
                "backend_truncated": False, "omitted_lines": 0, "truncated_lines": 0, "redacted_lines": 0}
    if query_type == "topology.service.v1":
        data = {"service": {}, "edges": []}
    return {"fact_id": "obs-1", "query_type": query_type, "deployment_target_id": "target",
            "binding_fingerprint": "a" * 64, "observed_at": time,
            "source": {"integration_id": "integration", "integration_revision": "revision", "capability_version": "1"},
            "scope": {"cluster_id": "cluster", "namespace": "shop", "deployment": "checkout"},
            "query": {**window, "rendered_digest": "b" * 64}, "gaps": [], "data": data}


def fact_context(facts):
    return {"input_operation_id": None, "references": [
        {"fact_id": item["fact"]["fact_id"], "origin_input_id": None,
         "observed_at": item["fact"]["observed_at"], "relation": "unknown"} for item in facts]}


def result_envelope(name, value):
    if name == "DshObservabilityToolFact":
        return value
    if name == "DshAcceptedObservabilityFact":
        return {"tool_revision": "observation@1", "fact": value, "display": fact_display()}
    if name == "DshFactsResponse":
        facts = [result_envelope("DshAcceptedObservabilityFact", value)]
        return {"request_id": "request", "facts": facts, "fact_context": fact_context(facts)}
    if name == "DshToolResultPackage":
        return {TOOL_RESULT_MARKER: True, "fact_id": value["fact_id"], "fact": value}
    return {"status": "fetched", "request_id": "1" * 32, "tool_call_id": "call", "fact": value,
            "budget": {"calls_remaining": 1, "result_bytes_remaining": 65536}}


def grant():
    return {"capability": "g" * 43, "expires_at": "2026-10-30T00:15:00Z",
            "tools": [{"name": TOOL_K8S_DEPLOYMENT_STATUS, "version": 1,
                       "description": "Read Deployment status",
                       "input_schema": {"type": "object", "additionalProperties": False, "properties": {}}}],
            "skills": [],
            "max_calls": 8, "max_result_bytes": 131072}


def request():
    return {"capability": "g" * 43, "native_id": "native-1", "request_id": "1" * 32,
            "input_operation_id": "input-1",
            "tool_call_id": "call_1", "tool": TOOL_K8S_DEPLOYMENT_STATUS,
            "tool_version": 1, "arguments": {}}


def test_tool_proxy_schemas_accept_generic_facts_and_preserve_pending_and_errors():
    assert validate("DshToolGrant", grant()) == grant()
    assert validate("DshToolCallRequest", request()) == request()
    assert {"DshToolGrant", "DshToolCallRequest", "DshToolCallResult", "DshToolResultPackage"} <= SCHEMAS.keys()
    budget = {"calls_remaining": 7, "result_bytes_remaining": 120000}
    ids = {key: request()[key] for key in ("request_id", "tool_call_id")}
    validate("DshToolCallResult", {"status": "fetched", **ids, "fact": fact(), "budget": budget})
    validate("DshToolCallResult", {"status": "pending", **ids, "command_ref": "command-1", "budget": budget})
    for code, (_, message) in ERRORS.items():
        validate("DshToolCallResult", {"error": {"code": code, "message": message}, "request_id": "1" * 32})
    validate("DshToolResultPackage", {TOOL_RESULT_MARKER: True, "fact_id": fact()["fact_id"], "fact": fact()})


def test_grant_v2_accepts_exact_tool_skill_and_utf8_byte_limits():
    value = grant()
    value["tools"] = [{**value["tools"][0], "name": f"tool_{i}", "description": "中" * 170 + "aa"}
                      for i in range(16)]
    value["skills"] = [{**skill(), "name": f"skill-{i}", "description": "中" * 66 + "aa",
                       "content": "中" * 5461 + "a"} for i in range(8)]
    assert validate("DshToolGrant", value) == value
    for invalid in (
        {**value, "tools": [*value["tools"], {**value["tools"][0], "name": "seventeenth"}]},
        {**value, "skills": [*value["skills"], {**skill(), "name": "ninth"}]},
        {**value, "skills": [skill(), skill()]},
        {**value, "timeout_ms": 1000},
    ):
        with pytest.raises(DshContractError):
            validate("DshToolGrant", invalid)
    for collection, field in (("tools", "description"), ("skills", "description"), ("skills", "content")):
        invalid = copy.deepcopy(value)
        invalid[collection][0][field] += "a"
        with pytest.raises(DshContractError):
            validate("DshToolGrant", invalid)
    for field in ("description", "input_schema"):
        invalid = grant()
        del invalid["tools"][0][field]
        with pytest.raises(DshContractError):
            validate("DshToolGrant", invalid)
    for name in ("UPPER", "space name", "under_score"):
        with pytest.raises(DshContractError):
            validate("DshToolGrant", {**grant(), "skills": [{**skill(), "name": name}]})


@pytest.mark.parametrize("change", [
    {"actor_id": "forged"}, {"native_id": ""}, {"capability": "short"},
    {"request_id": "g" * 32}, {"tool_call_id": "x" * 201}, {"tool_version": True}, {"tool_version": 1.0},
    {"arguments": []}, {"arguments": {"large": "x" * MAX_TOOL_REQUEST_BYTES}},
])
def test_call_rejects_forged_identity_and_malformed_or_oversized_values(change):
    with pytest.raises(DshContractError):
        validate("DshToolCallRequest", {**request(), **change})


@pytest.mark.parametrize("change", [{"tools": []}, {"max_calls": 0}, {"max_result_bytes": 0},
                                    {"tools": grant()["tools"] * 2}, {"expires_at": "2026-10-30T00:15:00"}])
def test_grant_requires_bounded_positive_budget_unique_tools_and_utc_expiry(change):
    with pytest.raises(DshContractError):
        validate("DshToolGrant", {**grant(), **change})


def test_result_package_cannot_claim_different_fact_or_mix_pending_and_fetched():
    package = {TOOL_RESULT_MARKER: True, "fact_id": "different", "fact": fact()}
    with pytest.raises(DshContractError):
        validate("DshToolResultPackage", package)
    value = {"status": "pending", "request_id": "1" * 32, "tool_call_id": "call_1",
             "command_ref": "command-1", "budget": {"calls_remaining": 7, "result_bytes_remaining": 1},
             "fact": copy.deepcopy(fact())}
    with pytest.raises(DshContractError):
        validate("DshToolCallResult", value)


def test_provider_envelopes_and_source_are_strict_at_every_owned_level():
    value = {"request_id": "1" * 32, "tool": "netdev_interfaces", "tool_version": 1,
             "target": {"target_id": "device-1", "resource_type": "synthetic.netdevice@1",
                        "identity": {"site": "lab", "hostname": "switch"}, "anchor": {"serial": "SN1"}},
             "arguments": {"interface": "eth0"},
             "limits": {"max_result_bytes": 65536, "deadline": "2026-10-31T00:00:12Z"}}
    result = {"target_id": "device-1", "anchor": {"serial": "SN1"},
              "observed_at": fact()["observed_at"], "data": fact()["data"], "gaps": []}
    assert validate("DshProviderRequest", value) == value
    assert validate("DshProviderResult", result) == result
    for name, original, changes in (
        ("DshProviderRequest", value, [
            {"actor_id": "forged"}, {"target": {**value["target"], "team_id": "forged"}},
            {"limits": {**value["limits"], "max_result_bytes": 65537}},
            {"limits": {**value["limits"], "timeout_ms": 12}}, {"tool_version": True},
        ]),
        ("DshProviderResult", result, [{"gaps": ["raw private text"]}, {"source": fact()["source"]}]),
        ("DshToolFact", fact(), [{"source": {**fact()["source"], "token": "forged"}},
                                {"source": {"provider_kind": "connector", "ref": "x"}}, {"data": []}]),
    ):
        for change in changes:
            with pytest.raises(DshContractError):
                validate(name, {**original, **change})


def test_display_wire_shapes_cover_all_cards_and_preserve_fixed_fact_metadata():
    field = {"path": "data.total", "label": "Total", "format": "number"}
    value = fact_display()
    value["sections"] += [
        {"type": "kv", "fields": [field]},
        {"type": "series", "rows": "data.samples[]", "time": "timestamp", "value": "reading"},
        {"type": "list", "rows": "data.items[]", "fields": [{**field, "path": "name"}]},
        {"type": "text", "path": "data.notes"},
    ]
    assert validate("DshFactDisplay", value) == value
    action = {"label": "Bounce interface", "description": "Restart the selected interface",
              "argument_fields": [{"field": "interface", "label": "Interface", "format": "mono"}],
              "impact_template": "Interrupt {interface}", "post_check": "Check interface state"}
    assert validate("DshActionDisplay", action) == action
    for change in ({"tool_revision": "override"}, {"source": "override"},
                   {"sections": [{"type": "html", "path": "data.notes"}]},
                   {"sections": [{"type": "kv", "fields": [{**field, "format": "html"}]}]},
                   {"severity": [{"when": {"path": "data.total", "op": "eval", "value": 1}, "level": "critical"}]}):
        with pytest.raises(DshContractError):
            validate("DshFactDisplay", {**value, **change})


def test_display_count_depth_and_encoded_byte_limits_apply_inside_accepted_fact():
    from aiops.contracts.dsh_display import MAX_DISPLAY_BYTES

    def sized(size):
        value = {"title": "中" * 2048, "summary": "", "sections": []}
        remaining = size - len(canonical_json(value))
        value["summary"] = "中" * (remaining // 3) + "a" * (remaining % 3)
        assert len(canonical_json(value)) == size
        return value

    exact = sized(MAX_DISPLAY_BYTES)
    assert validate("DshAcceptedFact", {"tool_revision": fact()["tool_revision"], "fact": fact(), "display": exact})["display"] == exact
    field = {"path": "data.a.b.c.d.e", "label": "Value", "format": "text"}
    valid = {"title": "Fact", "sections": [{"type": "kv", "fields": [field] * 20}] * 8}
    # Counts are independent of the 8 KiB total: exercise each maximum separately.
    validate("DshFactDisplay", {**valid, "sections": valid["sections"][:1]})
    validate("DshFactDisplay", {**valid, "sections": [{"type": "text", "path": "data.notes"}] * 8})
    for invalid in (sized(MAX_DISPLAY_BYTES + 1),
                    {**valid, "sections": [{"type": "text", "path": "data.notes"}] * 9},
                    {**valid, "sections": [{"type": "kv", "fields": [field] * 21}]},
                    {**valid, "sections": [{"type": "text", "path": "data.a.b.c.d.e.f"}]},
                    {**valid, "sections": [{"type": "table", "rows": "data.items[]", "columns": [], "max_rows": 201}]}):
        with pytest.raises(DshContractError):
            validate("DshAcceptedFact", {"tool_revision": fact()["tool_revision"], "fact": fact(), "display": invalid})


@pytest.mark.parametrize("name", ["DshResourceDisplay", "DshActionDisplay"])
def test_each_display_has_an_independent_utf8_size_limit(name):
    from aiops.contracts.dsh_display import MAX_DISPLAY_BYTES

    fields = [{"field": "identity.hostname", "label": "中" * 100, "format": "mono"}] * 10
    if name == "DshResourceDisplay":
        value = {"label": "Device", "icon": "network", "category": "network",
                 "title": "{identity.hostname}", "subtitle": "{environment}",
                 "list_fields": fields, "detail_fields": fields}
        text_field = "subtitle"
    else:
        value = {"label": "Inspect", "description": "Read state", "argument_fields": fields,
                 "impact_template": "中" * 1000, "post_check": "Check state"}
        text_field = "post_check"
    remaining = MAX_DISPLAY_BYTES - len(canonical_json(value))
    assert remaining > 0
    value[text_field] += "中" * (remaining // 3) + "a" * (remaining % 3)
    assert len(canonical_json(value)) == MAX_DISPLAY_BYTES
    validate(name, value)
    value[text_field] += "a"
    with pytest.raises(DshContractError):
        validate(name, value)


@pytest.mark.parametrize("metric", [
    "pod_ready", "pod_restarts", "container_waiting", "container_last_terminated",
    "deployment_available_replicas", "http_request_rate", "http_5xx_rate", "http_latency_p95",
])
def test_observability_inputs_accept_only_fixed_templates_and_literal_log_filters(metric):
    name = "DshQueryMetricsInput"
    assert validate(name, {"metric": metric}) == {"metric": metric}
    assert validate(name, {"metric": metric, "window": "6h", "pod_name": "checkout.api-0",
                           "end": "2026-10-30T12:00:00.123456789+08:00"})
    logs = {"contains": ['"} or {namespace=~".+"}', "\\", "|= another"],
            "exclude": ["literal"], "errors_only": False, "limit": 30}
    assert validate("DshQueryLogsInput", logs) == logs
    assert validate("DshQueryLogsInput", {}) == {}


@pytest.mark.parametrize("schema,base", [("DshQueryMetricsInput", {"metric": "pod_ready"}),
                                        ("DshQueryLogsInput", {})])
@pytest.mark.parametrize("field", ["query", "promql", "logql", "namespace", "selector", "label", "url",
                                   "integration_id", "endpoint", "cluster_id", "deployment_target_id"])
def test_observability_inputs_reject_query_language_and_model_selected_scope(schema, base, field):
    value = {**base, field: "other"}
    with pytest.raises(DshContractError):
        validate(schema, value)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(SCHEMAS[schema]).validate(value)


@pytest.mark.parametrize("schema,value", [
    ("DshQueryMetricsInput", {}), ("DshQueryMetricsInput", {"metric": "cpu"}),
    ("DshQueryMetricsInput", {"metric": "pod_ready", "window": "5m"}),
    ("DshQueryLogsInput", {"window": "6h"}), ("DshQueryLogsInput", {"errors_only": 1}),
    ("DshQueryLogsInput", {"limit": True}), ("DshQueryLogsInput", {"limit": 0}),
    ("DshQueryLogsInput", {"limit": 31}), ("DshQueryLogsInput", {"contains": ["x"] * 4}),
    ("DshQueryLogsInput", {"contains": [""]}), ("DshQueryLogsInput", {"exclude": ["x" * 129]}),
    ("DshQueryLogsInput", {"container": "a.b"}), ("DshQueryLogsInput", {"container": "a" * 64}),
    ("DshQueryLogsInput", {"pod_name": "OtherTeam"}), ("DshQueryLogsInput", {"pod_name": "a" * 64}),
    ("DshQueryLogsInput", {"pod_name": ".".join(["a" * 63] * 4)}),
    ("DshQueryLogsInput", {"pod_name": "checkout\n"}),
    ("DshQueryLogsInput", {"end": "2026-10-30 12:00:00Z"}),
    ("DshQueryLogsInput", {"end": "2026-02-30T12:00:00Z"}),
    ("DshQueryLogsInput", {"end": "2026-10-30T12:00:00"}),
])
def test_observability_inputs_enforce_filter_name_time_and_numeric_bounds(schema, value):
    with pytest.raises(DshContractError):
        validate(schema, value)


@pytest.mark.parametrize("field", ["contains", "exclude"])
def test_log_literals_reject_every_control_character(field):
    for code in [*range(32), 127]:
        value = {field: ["literal" + chr(code)]}
        with pytest.raises(DshContractError):
            validate("DshQueryLogsInput", value)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.Draft202012Validator(SCHEMAS["DshQueryLogsInput"]).validate(value)


@pytest.mark.parametrize("entry", ["DshObservabilityToolFact", "DshToolCallResult", "DshToolResultPackage",
                                  "DshAcceptedObservabilityFact", "DshFactsResponse"])
@pytest.mark.parametrize("query_type", ["prometheus.metric.v1", "loki.logs.v1", "topology.service.v1"])
def test_observability_fact_union_round_trip_is_strict_and_openapi_synchronized(entry, query_type):
    value = result_envelope(entry, observability_fact(query_type))
    assert validate(entry, value) == value
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    jsonschema.Draft202012Validator({"$ref": "#/components/schemas/" + entry,
        "components": spec["components"]}, format_checker=jsonschema.FormatChecker()).validate(value)
    for change in ({"source": {**observability_fact()["source"], "endpoint": "private"}},
                   {"gaps": ["raw private text"]}, {"query_type": "shell"},
                   {"binding_fingerprint": "bad"}, {"query": {"rendered_digest": "a" * 64}}):
        with pytest.raises(DshContractError):
            validate(entry, result_envelope(entry, {**observability_fact(query_type), **change}))


@pytest.mark.parametrize("entry", ["DshObservabilityToolFact", "DshToolCallResult", "DshToolResultPackage",
                                  "DshAcceptedObservabilityFact", "DshFactsResponse"])
def test_observability_fact_wire_byte_limits_apply_at_nested_result_boundaries(entry):
    value = observability_fact("loki.logs.v1")
    value["data"]["lines"][0]["line"] = "中" * 341 + "a"
    assert validate(entry, result_envelope(entry, value))
    value["data"]["lines"][0]["line"] += "a"
    with pytest.raises(DshContractError):
        validate(entry, result_envelope(entry, value))
    value = observability_fact()
    value["query"]["rendered"] = "中" * 342
    with pytest.raises(DshContractError):
        validate(entry, result_envelope(entry, value))
    value = observability_fact("topology.service.v1")
    value["data"] = {"text": "x" * 8192}
    with pytest.raises(DshContractError):
        validate(entry, result_envelope(entry, value))


def test_observability_gaps_and_errors_are_bounded_dto_support():
    for gap in ("owner_snapshot_invalid", "owner_unresolved", "owner_snapshot_incomplete",
                "deployment_identity_unverified", "deployment_recreated", "name_reused",
                "result_out_of_scope", "integration_scope_unverified", "logs_truncated"):
        assert validate("DshObservabilityToolFact", {**observability_fact(), "gaps": [gap]})
    for code, status in (("integration_unavailable", 503), ("integration_changed", 403), ("query_too_large", 400)):
        assert ERRORS[code][0] == status
        assert validate("DshToolCallResult", {"error": {"code": code, "message": ERRORS[code][1],
                                                       "gap": "integration_scope_unverified"}})


@pytest.mark.parametrize("query_type", ["prometheus.metric.v1", "loki.logs.v1"])
def test_runtime_callback_consumer_accepts_observability_union_without_tool_registration(query_type):
    from test_dsh_runtime_tool_proxy import gate_for, notification, callback_for, CallbackResponse

    admission = gate_for().admit(notification(), now=0)
    result = result_envelope("DshToolCallResult", observability_fact(query_type))
    result['fact']['scope']['owner_scrape_interval_seconds'] = 15
    result['fact']['gaps'] = ['owner_coverage_limited']
    result.update(request_id=admission.request_id, tool_call_id=admission.call["tool_call_id"])
    callback, _, _ = callback_for(CallbackResponse(result))
    assert callback.call(admission, runtime_epoch="runtime-1") == result


@pytest.mark.parametrize("entry", ["DshObservabilityToolFact", "DshAcceptedObservabilityFact", "DshFactsResponse"])
@pytest.mark.parametrize("query_type,change", [
    ("prometheus.metric.v1", lambda data: data.update(series=data["series"] * 31)),
    ("prometheus.metric.v1", lambda data: data["series"][0].pop("pod")),
    ("prometheus.metric.v1", lambda data: data["series"][0].update(namespace="other")),
    ("prometheus.metric.v1", lambda data: data["series"][0].update(first=[1, 2, 3])),
    ("prometheus.metric.v1", lambda data: data["series"][0].update(last=[1, float("nan")])),
    ("loki.logs.v1", lambda data: data.update(lines=data["lines"] * 31)),
    ("loki.logs.v1", lambda data: data.update(effective_limit=True)),
    ("loki.logs.v1", lambda data: data["lines"][0].update(label="private")),
])
def test_observability_data_rejects_oversized_rows_missing_identity_and_nonfinite_samples(entry, query_type, change):
    value = observability_fact(query_type)
    change(value["data"])
    with pytest.raises(DshContractError):
        validate(entry, result_envelope(entry, value))


@pytest.mark.parametrize("suffix", ["+01:60", "-01:60", "+00:99", "+24:00", "+01:30:00",
                                    "+00:00:00.1", "+0130", "+01"])
def test_rfc3339_rejects_invalid_offsets_across_public_dtos_and_openapi(suffix):
    from test_dsh_runtime_service import fact as read_fact

    timestamp = "2026-11-01T12:00:00" + suffix
    cases = [
        ("DshQueryMetricsInput", {"metric": "pod_ready"}, ("end",)),
        ("DshQueryLogsInput", {}, ("end",)),
        ("DshToolFact", fact(), ("deployment_created_at",)),
        ("DshReadFact", read_fact(), ("data", "created_at")),
    ]
    for query_type in ("prometheus.metric.v1", "loki.logs.v1", "topology.service.v1"):
        value = observability_fact(query_type)
        for path in (("observed_at",), ("query", "start"), ("query", "end")):
            cases.append(("DshObservabilityToolFact", value, path))
        if query_type != "topology.service.v1":
            name = "DshMetricsData" if query_type == "prometheus.metric.v1" else "DshLogsData"
            for path in (("window", "start"), ("window", "end")):
                cases.append((name, value["data"], path))
            if query_type == "loki.logs.v1":
                cases.append((name, value["data"], ("lines", 0, "ts")))
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    for name, original, path in cases:
        value = copy.deepcopy(original)
        target = value
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = timestamp
        with pytest.raises(DshContractError):
            validate(name, value)
        # Pattern must reject invalid offsets without optional format-checker support.
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.Draft202012Validator({"$ref": "#/components/schemas/" + name,
                "components": spec["components"]}).validate(value)


@pytest.mark.parametrize("suffix,accepted", [("Z", True), ("+00:00", True), ("-00:00", True),
                                            ("+08:00", False), ("-05:30", False)])
def test_legacy_tool_grant_expiry_remains_utc_only(suffix, accepted):
    value = {**grant(), "expires_at": "2026-11-01T12:00:00.123456789012345678" + suffix}
    if accepted:
        assert validate("DshToolGrant", value) == value
    else:
        with pytest.raises(DshContractError):
            validate("DshToolGrant", value)


@pytest.mark.parametrize("clock", ["24:00:00", "12:60:00", "12:00:60"])
def test_rfc3339_rejects_out_of_range_clock_components(clock):
    with pytest.raises(DshContractError):
        validate("DshQueryLogsInput", {"end": "2026-11-01T" + clock + "Z"})


@pytest.mark.parametrize('entry',['DshObservabilityToolFact','DshToolCallResult','DshToolResultPackage','DshAcceptedObservabilityFact','DshFactsResponse'])
def test_coverage_gap_and_fixed_scrape_interval_share_contract_with_old_history(entry):
    old=observability_fact()
    assert validate(entry,result_envelope(entry,old))
    current=copy.deepcopy(old)
    current['gaps']=['owner_coverage_limited']
    current['scope']['owner_scrape_interval_seconds']=15
    value=result_envelope(entry,current)
    assert validate(entry,value)==value
    spec=json.loads(Path('api/openapi/gateway-v1.json').read_text())
    jsonschema.Draft202012Validator({'$ref':'#/components/schemas/'+entry,'components':spec['components']}).validate(value)
    for bad in (0,14,16,True,'15',None):
        current['scope']['owner_scrape_interval_seconds']=bad
        with pytest.raises(DshContractError):validate(entry,result_envelope(entry,current))
