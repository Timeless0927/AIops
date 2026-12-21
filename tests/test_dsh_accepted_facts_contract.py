"""Accepted history shares one strict DTO boundary without converting facts."""
import copy
import json
from datetime import datetime
from pathlib import Path

import jsonschema
import pytest

from aiops.contracts.dsh import DshContractError, canonical_json, validate
from aiops.contracts.dsh_display import MAX_DISPLAY_BYTES
from dsh_tool_contract_fixtures import fact_display, tool_fact
from test_dsh_tool_proxy_contract import observability_fact, result_envelope, fact_context


def openapi_validator(name):
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    checker = jsonschema.FormatChecker()

    # Minimal environments need no optional RFC3339 package for calendar checks.
    @checker.checks("date-time", raises=ValueError)
    def date_time(value):
        return not isinstance(value, str) or datetime.fromisoformat(value.replace("Z", "+00:00")).utcoffset() is not None

    return jsonschema.Draft202012Validator(
        {"$ref": "#/components/schemas/" + name, "components": spec["components"]},
        format_checker=checker)


def test_history_response_preserves_mixed_generic_and_observability_facts():
    generic = {"tool_revision": tool_fact()["tool_revision"], "fact": tool_fact(), "display": fact_display()}
    observed = [result_envelope("DshAcceptedObservabilityFact", {**observability_fact(kind), "fact_id": kind})
                for kind in ("prometheus.metric.v1", "loki.logs.v1", "topology.service.v1")]
    facts = [generic, *observed]
    value = {"request_id": "request", "facts": facts, "fact_context": fact_context(facts)}
    original = copy.deepcopy(value)
    assert validate("DshFactsResponse", value) == original
    openapi_validator("DshFactsResponse").validate(value)
    assert value == original
    for empty in ([], [{**generic, "fact": {**generic["fact"], "fact_id": f"fact-{i}"}} for i in range(100)]):
        assert validate("DshFactsResponse", {**value, "facts": empty, "fact_context": fact_context(empty)})["facts"] == empty


@pytest.mark.parametrize("name,fact", [
    ("DshAcceptedFact", observability_fact()),
    ("DshAcceptedObservabilityFact", tool_fact()),
])
def test_accepted_wrappers_reject_crossed_fact_families(name, fact):
    value = {"tool_revision": "observation@1", "fact": fact, "display": fact_display()}
    with pytest.raises(DshContractError):
        validate(name, value)
    with pytest.raises(jsonschema.ValidationError):
        openapi_validator(name).validate(value)


@pytest.mark.parametrize("entry", ["DshAcceptedObservabilityFact", "DshFactsResponse"])
def test_accepted_observability_rejects_extra_missing_and_mixed_fields(entry):
    accepted = result_envelope("DshAcceptedObservabilityFact", observability_fact())
    bad = [
        {**accepted, "raw": "private"},
        {key: value for key, value in accepted.items() if key != "display"},
        {key: value for key, value in accepted.items() if key != "fact"},
        {**accepted, "fact": {**accepted["fact"], "tool_revision": "query_metrics@1"}},
        {**accepted, "display": {**accepted["display"], "html": "private"}},
    ]
    values = bad if entry != "DshFactsResponse" else [
        {"request_id": "request", "facts": [item], "fact_context": fact_context([accepted])} for item in bad]
    if entry == "DshFactsResponse":
        values.extend([{"request_id": "request", "facts": [accepted], "fact_context": fact_context([accepted]), "raw": True},
                       {"request_id": "request", "facts": [accepted] * 101, "fact_context": fact_context([accepted])}])
    for value in values:
        with pytest.raises(DshContractError):
            validate(entry, value)
        with pytest.raises(jsonschema.ValidationError):
            openapi_validator(entry).validate(value)


@pytest.mark.parametrize("entry", ["DshAcceptedObservabilityFact", "DshFactsResponse"])
def test_accepted_observability_rejects_invalid_times_in_every_nested_position(entry):
    paths = [("observed_at",), ("query", "start"), ("query", "end"),
             ("data", "window", "start"), ("data", "window", "end"),
             ("data", "lines", 0, "ts")]
    for timestamp in ("2026-11-01T12:00:00+01:60", "2026-02-30T12:00:00Z",
                      "2026-11-01T12:00:00", "2026-11-01T12:00:00Z\n"):
        for path in paths:
            fact = observability_fact("loki.logs.v1")
            target = fact
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = timestamp
            value = result_envelope(entry, fact)
            with pytest.raises(DshContractError):
                validate(entry, value)
            assert not openapi_validator(entry).is_valid(value), (timestamp, path)


@pytest.mark.parametrize("entry", ["DshAcceptedObservabilityFact", "DshFactsResponse"])
@pytest.mark.parametrize("kind,maximum", [("prometheus.metric.v1", 12 * 1024),
                                       ("loki.logs.v1", 24 * 1024),
                                       ("topology.service.v1", 8 * 1024)])
def test_accepted_observability_enforces_exact_family_wire_limits(entry, kind, maximum):
    fact = observability_fact(kind)
    if kind == "prometheus.metric.v1":
        fact["data"]["series"] = [{**fact["data"]["series"][0], "reason": "x"} for _ in range(30)]
    elif kind == "loki.logs.v1":
        fact["data"]["lines"] = [{**fact["data"]["lines"][0], "line": "中" * 300} for _ in range(30)]
    else:
        fact["data"] = {"text": "中" * maximum}
    # Both sides remain schema-valid: only the existing UTF-8 semantic cap differs.
    if kind == "prometheus.metric.v1":
        rows, field = fact["data"]["series"], "reason"
    elif kind == "loki.logs.v1":
        rows, field = fact["data"]["lines"], "line"
    else:
        rows, field = [fact["data"]], "text"
    for row in rows:
        row[field] = "x"
    remaining = maximum - len(canonical_json(fact))
    for row in rows:
        size = min(remaining, 900 if kind == "loki.logs.v1" else 600) if kind != "topology.service.v1" else remaining
        row[field] += "中" * (size // 3) + "a" * (size % 3)
        remaining -= size
    assert remaining == 0 and len(canonical_json(fact)) == maximum
    value = result_envelope(entry, fact)
    openapi_validator(entry).validate(value)
    assert validate(entry, value) == value
    rows[-1][field] += "a"
    value = result_envelope(entry, fact)
    openapi_validator(entry).validate(value)
    with pytest.raises(DshContractError):
        validate(entry, value)


@pytest.mark.parametrize("entry", ["DshAcceptedObservabilityFact", "DshFactsResponse"])
def test_accepted_observability_reuses_display_wire_limit(entry):
    display = {"title": "中" * 2048, "summary": "", "sections": []}
    remaining = MAX_DISPLAY_BYTES - len(canonical_json(display))
    display["summary"] = "中" * (remaining // 3) + "a" * (remaining % 3)
    value = result_envelope(entry, observability_fact())
    accepted = value["facts"][0] if entry == "DshFactsResponse" else value
    accepted["display"] = display
    assert validate(entry, value) == value
    display["summary"] += "a"
    openapi_validator(entry).validate(value)
    with pytest.raises(DshContractError):
        validate(entry, value)


@pytest.mark.parametrize('fault', ['missing', 'extra', 'duplicate', 'relation', 'mismatched_ids', 'bad_time'])
def test_gateway_fact_context_is_strict_and_matches_actual_references(fault):
    facts = [{'tool_revision': tool_fact()['tool_revision'], 'fact': tool_fact(), 'display': fact_display()}]
    value = {'request_id': 'test', 'facts': facts, 'fact_context': fact_context(facts)}
    ref = value['fact_context']['references'][0]
    if fault == 'missing':
        del value['fact_context']
    elif fault == 'extra':
        ref['source'] = 'model-claimed-source'
    elif fault == 'duplicate':
        value['fact_context']['references'].append(copy.deepcopy(ref))
    elif fault == 'relation':
        ref['relation'] = 'same_input'
    elif fault == 'mismatched_ids':
        ref['fact_id'] = 'foreign'
    else:
        ref['observed_at'] = '2026-02-30T00:00:00Z'
    with pytest.raises(DshContractError):
        validate('DshFactsResponse', value)


def test_gateway_history_provenance_does_not_change_runtime_display_contract():
    event = {'seq': 0, 'type': 'answer', 'time': '2026-10-26T00:00:00Z',
             'display': {'summary': 'Old answer', 'fact_refs': []}}
    assert validate('DshRuntimeDisplayEvent', event) == event
    with pytest.raises(DshContractError):
        validate('DshDisplayEvent', event)
    gateway = {**event, 'fact_context': {'input_operation_id': None, 'references': []}}
    assert validate('DshDisplayEvent', gateway) == gateway
    with pytest.raises(DshContractError):
        validate('DshRuntimeDisplayEvent', gateway)
    del gateway['display']['fact_refs']
    with pytest.raises(DshContractError):
        validate('DshDisplayEvent', gateway)


@pytest.mark.parametrize("name", ["DshAcceptedFact", "DshAcceptedObservabilityFact"])
@pytest.mark.parametrize("nested", [False, True])
def test_accepted_revision_is_required_and_strict_at_each_boundary(name, nested):
    accepted = ({"tool_revision": tool_fact()["tool_revision"], "fact": tool_fact(), "display": fact_display()}
                if name == "DshAcceptedFact" else result_envelope(name, observability_fact()))
    entry = "DshFactsResponse" if nested else name
    def envelope(item):
        return {"request_id": "revision", "facts": [item], "fact_context": fact_context([item])} if nested else item
    assert validate(entry, envelope(accepted)) == envelope(accepted)
    openapi_validator(entry).validate(envelope(accepted))
    missing = {key: value for key, value in accepted.items() if key != "tool_revision"}
    invalid = [missing, *[{**accepted, "tool_revision": revision} for revision in (
        None, 1, "", "observation", "observation@0", "observation@01", "Observation@1",
        "x" * 199 + "@1", "observation@1/extra")]]
    for item in invalid:
        with pytest.raises(DshContractError):
            validate(entry, envelope(item))
        with pytest.raises(jsonschema.ValidationError):
            openapi_validator(entry).validate(envelope(item))


@pytest.mark.parametrize("nested", [False, True])
def test_generic_accepted_revision_must_equal_original_fact_revision(nested):
    fact = tool_fact()
    accepted = {"tool_revision": "different_tool@2", "fact": fact, "display": fact_display()}
    entry = "DshFactsResponse" if nested else "DshAcceptedFact"
    value = {"request_id": "revision", "facts": [accepted], "fact_context": fact_context([accepted])} if nested else accepted
    # JSON Schema validates syntax; only the semantic validator enforces equality.
    openapi_validator(entry).validate(value)
    with pytest.raises(DshContractError):
        validate(entry, value)
    assert fact == tool_fact()


def test_observability_wrapper_revision_is_independent_of_display_and_original_payload():
    original = observability_fact()
    value = result_envelope("DshAcceptedObservabilityFact", copy.deepcopy(original))
    value["display"] = {"title": "different_tool@99", "sections": []}
    assert validate("DshAcceptedObservabilityFact", value) == value
    assert value["tool_revision"] == "observation@1"
    assert value["fact"] == original and "tool_revision" not in original
