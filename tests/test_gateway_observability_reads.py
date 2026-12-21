"""Public observation read orchestration with real owners and bounded adapters."""
import copy
import hashlib
import json
from contextlib import closing
from dataclasses import replace

import pytest

from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.observability_reads import ObservationReadError, ObservabilityReads
from tests.observability_read_fixtures import (
    END, END_SECONDS, ANCHOR, CREATED, REQUEST, READ_SCOPE,
    owner_row, owner_rows, owner_envelope, metric_envelope, log_line, logs_envelope,
    observation,
)


@pytest.mark.parametrize("metric", ["pod_ready", "pod_restarts", "container_waiting", "container_last_terminated",
    "deployment_available_replicas", "http_request_rate", "http_5xx_rate", "http_latency_p95"])
def test_read_metric_templates_fixture_projection_and_frozen_source(observation, metric):
    f = observation
    f.response = metric_envelope(metric)
    result = f.read(arguments={"metric": metric})
    assert result["query_type"] == "prometheus.metric.v1" and result["data"]["metric"] == metric
    assert result["data"]["series"][0]["last"] == [END_SECONDS, 2]
    assert result['gaps'] == []
    assert result["source"] == {"integration_id": "prom-test", "integration_revision": "registry-revision:one", "capability_version": "1"}
    assert len(f.calls) == 2 and f.hooks == 2
    assert f.calls[0][0]["max_series"] == 200 and f.calls[1][0]["max_series"] == 30
    assert all(timeout == 6 and rid == REQUEST for _, timeout, rid, _ in f.calls)
    assert f.coverage_calls[0][2:] == ("2026-11-01T10:55:00Z", END)


def test_read_logs_uses_prom_owner_and_backward_extra_line(observation):
    f = observation
    f.response = logs_envelope([log_line(ts=str((END_SECONDS - 2) * 1_000_000_000)), log_line("new")])
    result = f.read("query_logs", {"limit": 1})
    assert result["data"]["lines"][0]["line"] == "new"
    assert result["data"]["returned_by_backend"] == 2
    assert result["data"]["limit_reached"] and result["gaps"] == ["logs_truncated"]
    assert f.calls[1][0]["limit"] == f.calls[1][0]["max_lines"] == 2
    assert f.calls[1][0]["direction"] == "backward" and f.calls[1][0]["mode"] == "raw_page"


@pytest.mark.parametrize('tool',['query_metrics','query_logs'])
def test_empty_authorized_pod_scope_skips_main(observation,tool):
    f=observation
    f.ownership=owner_envelope([r for r in owner_rows() if r['metric']['aiops_part'].startswith('dep_created')])
    result=f.read(tool)
    assert result['scope']['pod_count']==0 and result['scope']['pods_digest']==hashlib.sha256(b'[]').hexdigest()
    assert result['gaps']==['owner_unresolved'] and len(f.calls)==1
    assert result['data']['series' if tool=='query_metrics' else 'lines']==[]
    assert 'main_skipped' in result['query']['rendered']


def test_read_scope_proof_current_registry_closed_even_for_logs(observation):
    f=observation
    registry=MCPRegistry(f.registry.database,clock=lambda:f.source.now[0])
    f.reader=ObservabilityReads(registry,audit=f.audit,clock=lambda:f.source.now[0],monotonic=lambda:0,fact_id=lambda:'never')
    with pytest.raises(ObservationReadError) as error:f.read('query_logs')
    assert (error.value.code,error.value.gap)==('integration_unavailable','integration_scope_unverified')
    assert not f.calls


@pytest.mark.parametrize("field", ["query", "namespace", "scope", "integration_id", "endpoint"])
def test_read_rejects_model_scope_before_any_io(observation, field):
    f = observation
    with pytest.raises(ObservationReadError) as error:
        f.read(arguments={"metric": "pod_ready", field: "other"})
    assert error.value.code == "invalid_request" and not f.calls


@pytest.mark.parametrize("metric", ["pod_ready", "pod_restarts", "container_waiting", "container_last_terminated",
    "deployment_available_replicas", "http_request_rate", "http_5xx_rate", "http_latency_p95"])
@pytest.mark.parametrize("violation", ["name", "job", "namespace", "identity", "extra", "missing"])
def test_read_all_metric_result_rules_reject_entire_response(observation, metric, violation):
    f = observation
    f.response = metric_envelope(metric)
    bad = copy.deepcopy(f.response["data"]["series"][0])
    labels = bad["metric"]
    if violation == "missing":
        labels.pop("__name__")
    else:
        key = {"name": "__name__", "job": "job", "namespace": "namespace", "extra": "exported_pod",
               "identity": "deployment" if metric == "deployment_available_replicas" else "pod"}[violation]
        labels[key] = "other-team-private"
    f.response["data"]["series"].append(bad)
    f.response["data"].update(series_count=2, returned_series=2)
    with pytest.raises(ObservationReadError) as error:
        f.read(arguments={"metric": metric})
    assert (error.value.code, error.value.gap) == ("scope_unverifiable", "result_out_of_scope")
    assert len(f.calls) == 2 and not error.value.pending
    audit = [item for item in f.audit.recent() if item["action"] == "observability_read_denied"]
    assert len(audit) == 1 and audit[0]["reason"] == "result_out_of_scope"
    assert audit[0]["after"] == {"out_of_scope_count": 1,
        "rendered_digest": hashlib.sha256(f.calls[1][0]["query"].encode()).hexdigest()}
    assert "other-team-private" not in json.dumps(audit)


@pytest.mark.parametrize("change", [{"namespace": "other"}, {"pod": "other-team"}, {"job": "shop/other"}, {"container": "other"}])
def test_read_logs_out_of_scope_extra_line_rejects_all_no_retry(observation, change):
    f = observation
    f.response = logs_envelope([log_line("safe"), log_line("private", **change)])
    with pytest.raises(ObservationReadError) as error:
        f.read("query_logs", {"container": "app", "limit": 1})
    assert error.value.gap == "result_out_of_scope" and len(f.calls) == 2
    denials = [item for item in f.audit.recent() if item["action"] == "observability_read_denied"]
    assert len(denials) == 1 and denials[0]["after"]["out_of_scope_count"] == 1
    assert "private" not in json.dumps(denials)


@pytest.mark.parametrize("kind", ["owner_truncated", "owner_count", "owner_labels", "main_count", "main_labels", "raw_64k", "failed_envelope", "bad_samples", "log_count", "bool_line_count"])
def test_read_response_bounds_before_projection(observation, kind):
    f = observation
    tool, args = "query_metrics", {"metric": "pod_ready"}
    if kind == "owner_truncated":
        f.ownership["data"]["series_count"] += 1
        f.ownership["truncated"] = True
    elif kind == "owner_count":
        f.ownership["data"]["series"] = owner_rows() * 30
    elif kind == "owner_labels":
        f.ownership["data"]["series"][0]["metric"].update({str(i): "v" for i in range(20)})
    elif kind == "main_count":
        f.response["data"]["series"] *= 31
        f.response["data"].update(returned_series=31, series_count=31)
    elif kind == "main_labels":
        f.response["data"]["series"][0]["metric"].update({str(i): "v" for i in range(20)})
    elif kind == "raw_64k":
        f.response["summary"] = "x" * (64 * 1024)
    elif kind == "failed_envelope":
        f.response["status"] = "failed"
    elif kind == "bad_samples":
        f.response["data"]["series"][0]["last_value"][1] = "NaN"
    elif kind == "bool_line_count":
        tool, args, f.response = "query_logs", {"limit": 1}, logs_envelope([log_line()])
        f.response["data"]["line_count"] = True
    else:
        tool, args, f.response = "query_logs", {"limit": 1}, logs_envelope([log_line()] * 3)
    with pytest.raises(ObservationReadError) as error:
        f.read(tool, args)
    assert error.value.code in {"integration_unavailable", "scope_unverifiable"}
    assert len(f.calls) == (1 if kind.startswith("owner_") else 2)
    assert error.value.gap == ("too_many_objects" if kind == "owner_truncated" else "invalid_response")


def test_read_logs_utf8_entire_sensitive_line_and_budget(observation):
    f = observation
    rows = [log_line("密" * 1500, ts=str((END_SECONDS - i) * 1_000_000_000)) for i in range(9)]
    # Raw response remains under 64 KiB while projected escaped control chars
    # force the full fact over 24 KiB; oldest projected rows are dropped.
    rows += [log_line("\x01" * 1024, ts=str((END_SECONDS - 10 - i) * 1_000_000_000)) for i in range(3)]
    rows += [log_line("prefix token=super-secret suffix", ts=str((END_SECONDS + 0) * 1_000_000_000))]
    f.response = logs_envelope(rows, total=31, truncated=True)
    result = f.read("query_logs", {"limit": 30, "window": "1h"})
    data = result["data"]
    assert data["truncated_lines"] == 9 and data["redacted_lines"] == 1
    assert any(line["line"] == "[REDACTED]" for line in data["lines"])
    assert data["backend_truncated"] and data["omitted_lines"] > 0
    assert result["gaps"] == ["logs_truncated"]
    assert len(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()) <= 24 * 1024
    assert all(len(line["line"].encode()) <= 1024 for line in data["lines"])
    assert "super-secret" not in json.dumps(result)


def test_read_metrics_omission_and_empty_backend(observation):
    f = observation
    f.response = metric_envelope(total=50)
    result = f.read()
    assert result["data"]["omitted_series"] == 49 and result["data"]["series_count"] == 50
    f.calls.clear()
    f.response = metric_envelope(rows=[])
    assert f.read()["data"]["series"] == []


def test_read_metrics_twelve_kib_budget_rejects(observation):
    f = observation
    rows = []
    for i in range(30):
        row = metric_envelope("container_waiting")["data"]["series"][0]
        row["metric"]["container"] = f"app-{i}"
        row["metric"]["reason"] = "x" * 256
        rows.append(row)
    f.response = metric_envelope("container_waiting", rows=rows)
    with pytest.raises(ObservationReadError) as error:
        f.read(arguments={"metric": "container_waiting"})
    assert error.value.gap == "output_truncated"


@pytest.mark.parametrize("kind", ["uid", "rs", "dep", "missing_identity", "float_identity"])
def test_read_ownership_identity_gaps_zero_main(observation, kind):
    f = observation
    rows = owner_rows()
    gap = {"uid": "name_reused", "rs": "name_reused", "dep": "deployment_recreated",
           "missing_identity": "deployment_identity_unverified", "float_identity": "deployment_identity_unverified"}[kind]
    if kind == "uid":
        rows.append(owner_row("pod_uid", pod="api-a-b", uid="uid-two"))
    if kind in {"rs", "dep", "float_identity"}:
        index = 4 if kind == "rs" else 6
        value = "1793419401" if kind == "rs" else (float(CREATED) if kind == "float_identity" else "1793419200.987654321")
        rows[index]["first_value"][1] = rows[index]["last_value"][1] = value
    if kind == "missing_identity":
        rows.pop(6)
    f.ownership = owner_envelope(rows)
    if kind in ('uid','rs'):
        result=f.read()
        assert result['scope']['pod_count']==0 and 'name_reused' in result['gaps'] and len(f.calls)==1
        return
    with pytest.raises(ObservationReadError) as error:
        f.read()
    assert error.value.gap == gap and len(f.calls) == 1


@pytest.mark.parametrize("mode", ["unrelated", "missing", "reused"])
def test_read_pod_not_in_scope_is_identical(observation, mode):
    f = observation
    rows = owner_rows()
    selected = "api-other" if mode == "unrelated" else "api-missing"
    if mode == "reused":
        rows.append(owner_row("pod_uid", pod="api-a-b", uid="uid-two"))
        selected = "api-a-b"
    f.ownership = owner_envelope(rows)
    with pytest.raises(ObservationReadError) as error:
        f.read(arguments={"metric": "pod_ready", "pod_name": selected})
    assert (error.value.code, error.value.gap, str(error.value)) == (
        "scope_unverifiable", "pod_not_in_scope", "Observation could not be verified")
    assert len(f.calls) == 1


@pytest.mark.parametrize("phase", ["first", "second"])
def test_read_hook_denial_commits_and_preserves_code(observation, phase):
    f = observation
    def hook(conn):
        f.hook(conn)
        return "principal_revoked" if phase == "first" or f.hooks == 2 else None
    with pytest.raises(ObservationReadError) as error:
        f.read(hook=hook)
    assert error.value.code == "principal_revoked" and len(f.calls) == (0 if phase == "first" else 1)
    with closing(f.registry.database.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE action='observation_fixture_hook'").fetchone()[0] == f.hooks-1
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE action='observability_read_denied'").fetchone()[0]==1


@pytest.mark.parametrize("drift", ["disabled", "revision", "verification"])
def test_read_binding_changed_between_owner_and_main(observation, drift):
    f = observation
    def mutate(f):
        if len(f.calls) == 1:
            values = {"enabled": False} if drift == "disabled" else {"name": "changed-revision"}
            if drift == "verification":
                f.registry.verify("prom-test", actor_id="admin", reason="reverify", request_id="drift",
                    probe=lambda *_: {"status": "ok", "capabilities": []})
            else:
                current = f.registry.get("prom-test")
                f.registry.update("prom-test", name=values.get("name", current["name"]), endpoint=current["endpoint"],
                    credential=None, capabilities=current["capabilities"], scopes=current["scopes"],
                    enabled=values.get("enabled", True), expected_revision=current["revision"],
                    actor_id="admin", reason="drift", request_id="drift")
    f.mutate = mutate
    with pytest.raises(ObservationReadError) as error:
        f.read()
    assert error.value.code in {"integration_changed", "verification_changed", "integration_unavailable"}
    assert len(f.calls) == 1 and f.hooks == 1


def test_read_no_retry_timeout_and_new_request_allowed(observation):
    f = observation
    def fail(f):
        raise TimeoutError("private backend detail")
    f.mutate = fail
    for request_id in (REQUEST, "b" * 32):
        with pytest.raises(ObservationReadError) as error:
            f.read(request_id=request_id)
        assert error.value.code == "integration_unavailable" and not error.value.pending
        assert "private" not in str(error.value)
    assert len(f.calls) == 2  # one attempt per explicit read, no automatic retry


def test_read_total_deadline_reduces_second_timeout(observation):
    f = observation
    f.mutate = lambda f: setattr(f, "tick", 8 if len(f.calls) == 1 else 9)
    assert f.read()["fact_id"] == "fixture-fact"
    assert [call[1] for call in f.calls] == [6, 4]


def test_read_deadline_exhausted_sends_zero_main(observation):
    f = observation
    f.mutate = lambda f: setattr(f, "tick", 12)
    with pytest.raises(ObservationReadError) as error:
        f.read()
    assert error.value.code == "integration_unavailable" and len(f.calls) == 1


def test_read_audit_failure_never_silent_success(observation):
    f=observation
    f.response=logs_envelope([log_line(pod='other')])
    class UnavailableAudit:
        def insert_in(self,*a,**kw):raise RuntimeError('unavailable')
    f.reader=ObservabilityReads(f.registry,audit=UnavailableAudit(),clock=lambda:f.source.now[0],monotonic=lambda:0,fact_id=lambda:'never')
    with pytest.raises(ObservationReadError) as error:f.read('query_logs')
    assert error.value.code=='audit_unavailable' and len(f.calls)==1


def test_read_source_mismatch_on_owner_rejected(observation):
    f=observation
    f.source.receipt_change=lambda *_:{'expected_digest':'0'*64}
    with pytest.raises(ObservationReadError) as error:f.read()
    assert error.value.code=='integration_unavailable' and len(f.calls)==1


def test_read_scope_identity_mismatch_and_request_bound(observation):
    f = observation
    for scope, args in [(replace(READ_SCOPE, namespace="other"), {"metric": "pod_ready"}),
                        (READ_SCOPE, {"metric": "pod_ready", "query": "x" * 65536})]:
        with pytest.raises(ObservationReadError):
            f.read(scope=scope, arguments=args)
    assert not f.calls


@pytest.mark.parametrize("field", ["pod_name", "namespace", "query", "endpoint"])
def test_read_argument_scope_injection_never_uses_environment_url(observation, monkeypatch, field):
    f = observation
    monkeypatch.setenv("AIOPS_PROMETHEUS_MCP_URL", "https://never.fixture.invalid")
    bindings = {} if field == "pod_name" else f.bindings
    with pytest.raises(ObservationReadError) as error:
        f.read(arguments={"metric": "pod_ready", field: "another"}, bindings=bindings)
    assert not f.calls
    assert error.value.code in {"invalid_request", "integration_unavailable", "integration_changed"}


def test_read_label_secret_redaction_and_exact_single_pod(observation):
    f = observation
    f.response = metric_envelope("container_waiting")
    f.response["data"]["series"][0]["metric"]["reason"] = "token=private"
    result = f.read(arguments={"metric": "container_waiting", "pod_name": "api-a-b"})
    assert result["data"]["series"][0]["reason"] == "[REDACTED]"
    assert 'pod="api-a-b"' in f.calls[1][0]["query"]
    assert "private" not in json.dumps(result)


def test_read_log_limit31_and_utf8_truncation_flags(observation):
    f = observation
    f.response = logs_envelope([log_line("密" * 400 if i == 0 else str(i),
        ts=str((END_SECONDS - i) * 1_000_000_000)) for i in range(31)])
    result = f.read("query_logs", {"limit": 30})
    assert result["data"]["returned_by_backend"] == 31 and len(result["data"]["lines"]) == 30
    assert result["data"]["limit_reached"] and result["data"]["truncated_lines"] == 1
    assert len(result["data"]["lines"][0]["line"].encode()) == 1023
    assert result["gaps"] == ["logs_truncated"]
