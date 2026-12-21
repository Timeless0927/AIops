"""Observability Reads consumes actual MCP facade envelopes with owned runners."""
import asyncio
import copy
from dataclasses import asdict
import pytest

from apps.aiops_k8s_gateway.observability_reads import ObservationReadError, ObservabilityReads
from tests.observability_read_fixtures import (
    observation, END_SECONDS, owner_rows, metric_envelope, logs_envelope, log_line,
    READ_SCOPE, REQUEST, ANCHOR,
)


class BackendRunner:
    def __init__(self, results):
        self.results, self.calls = results, []

    async def query_range(self, *arguments):
        self.calls.append(arguments)
        return copy.deepcopy(self.results)


def run_facade(tool, data, *, sent=None, start="2026-11-01T11:00:00Z", end="2026-11-01T12:00:00Z"):
    from apps.mcp_prometheus.facade import query_metrics
    from apps.mcp_loki.facade import query_logs
    runner = BackendRunner(data)
    request = {"cluster_id": "cluster-a", "namespace": "shop", "reason": "controlled fixture", "request_id": "a" * 32,
               "query": 'up{job="kube-state-metrics"}' if tool == "query_metrics" else '{namespace="shop",pod="api-a-b"}',
               "start": start, "end": end, "step": "60s", "max_series": 200,
               "max_lines": 31, "mode": "raw_page",
               "time_range": {"type": "absolute", "value": f"{start}/{end}"}}
    if sent is not None:
        request = sent
    result = asyncio.run((query_metrics if tool == "query_metrics" else query_logs)(request, runner=runner))
    assert len(runner.calls) == 1
    return asdict(result)


@pytest.mark.parametrize("tool", ["query_metrics", "query_logs"])
def test_actual_facade_envelopes_reach_scoped_read_with_fixture_proof(observation, tool):
    f = observation
    raw = [{"metric": row["metric"], "values": [row["first_value"]]} for row in owner_rows()]
    if tool == "query_metrics":
        row = metric_envelope()["data"]["series"][0]
        main = [{"metric": row["metric"], "values": [row["first_value"], row["last_value"]]}]
    else:
        row = log_line()
        main = [{"stream": row["labels"], "values": [[row["ts"], row["line"]]]}]
    def invoke_facade(f):
        if len(f.calls) == 1:
            f.ownership = run_facade("query_metrics", raw, sent=f.calls[-1][0])
        else:
            f.response = run_facade(tool, main, sent=f.calls[-1][0])
    f.mutate = invoke_facade
    result = f.read(tool)
    assert result["data"]["series"][0]["last"] == [END_SECONDS, 2] if tool == "query_metrics" else result["data"]["lines"][0]["line"] == "fixture line"
    assert len(f.calls) == 2


def test_actual_facade_preserves_decimal_creation_string_but_float_is_unverified(observation):
    f = observation
    raw = [{"metric": row["metric"], "values": [row["first_value"]]} for row in owner_rows()]
    raw[6]["values"][0][1] = float(raw[6]["values"][0][1])
    f.ownership = run_facade("query_metrics", raw, start="2026-11-01T11:59:00Z")
    with pytest.raises(ObservationReadError) as error:
        f.read()
    assert error.value.gap == "deployment_identity_unverified" and len(f.calls) == 1


def test_actual_loki_facade_removed_raw_payload_is_explicit_gap(observation):
    f = observation
    row = log_line("x" * 25000)
    f.response = run_facade("query_logs", [{"stream": row["labels"], "values": [[row["ts"], row["line"]]]}])
    assert f.response["truncated"] and "raw_lines" not in f.response["data"]
    with pytest.raises(ObservationReadError) as error:
        f.read("query_logs")
    assert error.value.gap == "output_truncated" and len(f.calls) == 2


def test_actual_empty_loki_facade_result_projects_empty_lines(observation):
    f = observation
    raw = [{"metric": row["metric"], "values": [row["first_value"]]} for row in owner_rows()]
    f.ownership = run_facade("query_metrics", raw, start="2026-11-01T11:59:00Z")
    f.response = run_facade("query_logs", [])
    result = f.read("query_logs", {"limit": 10})
    assert result["data"]["lines"] == []
    assert result["data"]["returned_by_backend"] == 0


@pytest.mark.parametrize("offset", ["+01:60", "-01:60"])
def test_facade_result_rejects_invalid_rfc3339_offset(observation, offset):
    f = observation
    f.response = {"tool_name": "query_logs", "request_id": "a" * 32, "status": "succeeded",
                  "truncated": False, "errors": [], "data": {"raw_lines": [{
                      "ts": f"2026-11-01T11:59:00{offset}", "line": "bad time",
                      "labels": {"namespace": "shop", "pod": "api-a-b", "job": "shop/api-a-b", "container": "app"}}],
                      "returned_lines": 1, "total_matched": 1, "line_count": 1, "mode": "raw_page"}}
    with pytest.raises(ObservationReadError) as error:
        f.read("query_logs")
    assert error.value.gap == "invalid_response" and len(f.calls) == 2


@pytest.mark.parametrize("denial", [False, "", 0])
def test_invalid_hook_return_never_bypasses_binding_check(observation, denial):
    f = observation
    def hook(conn):
        f.hook(conn)
        return denial
    with pytest.raises(ObservationReadError) as error:
        f.read(hook=hook)
    assert error.value.code == "integration_unavailable" and not f.calls


def test_hook_exception_rolls_back_and_denial_is_durable(observation):
    f = observation
    def hook(conn):
        f.hook(conn)
        raise RuntimeError("private authorization detail")
    with pytest.raises(ObservationReadError) as error:
        f.read(hook=hook)
    assert error.value.code == "integration_unavailable" and not f.calls
    records = f.audit.recent()
    assert not any(row["action"] == "observation_fixture_hook" for row in records)
    assert sum(row["action"] == "observability_read_denied" for row in records) == 1


def test_main_source_mismatch_rejects_complete_fact(observation):
    f=observation
    f.source.receipt_change=lambda _f,r,_raw:{'expected_digest':'0'*64} if r['phase']=='main' else {}
    with pytest.raises(ObservationReadError) as error:f.read()
    assert error.value.code=='integration_unavailable' and len(f.calls)==2


@pytest.mark.parametrize("literal", ["token=fixture-secret", "-----BEGIN PRIVATE KEY-----"])
def test_original_bindings_cannot_change_the_frozen_dispatch(observation, literal):
    f = observation
    f.response = logs_envelope()
    def mutate(f):
        if len(f.calls) == 1:
            f.bindings["query_logs"]["integration_id"] = "attacker"
    f.mutate = mutate
    result = f.read("query_logs", {"contains": [literal]})
    assert result["source"]["integration_id"] == "prom-test" and len(f.calls) == 2
    assert "fixture-secret" not in result["query"]["rendered"]
    assert "PRIVATE KEY" not in result["query"]["rendered"]
    assert "[REDACTED]" in result["query"]["rendered"]


@pytest.mark.parametrize('unresolved', [False, True])
@pytest.mark.parametrize('coverage_claim', [False, True])
def test_backend_coverage_claim_does_not_expand_authorized_scope(observation, unresolved, coverage_claim):
    f=observation
    if unresolved:
        f.ownership['data']['series'].append({
            **copy.deepcopy(f.ownership['data']['series'][2]),
            'metric': dict(f.ownership['data']['series'][2]['metric'], pod='api-a-unknown')})
        f.ownership['data']['series_count'] += 1
        f.ownership['data']['returned_series'] += 1
    f.ownership['data']['coverage_proven']=coverage_claim
    f.response=logs_envelope()
    result=f.read('query_logs')
    assert result['scope']['pod_count']==1
    assert result['gaps']==(['owner_unresolved'] if unresolved else [])
    assert len(f.calls)==2


def test_unavailable_logs_binding_does_not_claim_prometheus_proof_failure(observation):
    f = observation
    f.bindings["query_logs"]["capability_version"] = "missing"
    with pytest.raises(ObservationReadError) as error:
        f.read("query_logs")
    assert error.value.code == "integration_unavailable" and error.value.gap == 'integration_scope_unverified'
    assert not f.calls
