"""Tests for the Prometheus query_metrics V1 facade."""

from __future__ import annotations

import asyncio
import sys
import json
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

# Shared owned-server fixture; each Module file remains independently selectable.
from test_platform_status_observability_tls import configure_consumer, tls_backend as _tls_backend  # noqa: F401

from aiops.contracts import ErrorCode
from apps.mcp_prometheus import facade
from apps.mcp_prometheus.facade import PrometheusBackendError, PrometheusTimeoutError, query_metrics


class FakeRunner:
    def __init__(self, results: list[dict[str, Any]] | None = None, error: Exception | None = None) -> None:
        self.results = results or []
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def query_range(self, query: str, start: str, end: str, step: str) -> list[dict[str, Any]]:
        self.calls.append({"query": query, "start": start, "end": end, "step": step})
        if self.error:
            raise self.error
        return self.results


def _args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "request_id": "req-1",
        "correlation_id": "corr-1",
        "cluster_id": "prod-a",
        "namespace": "default",
        "service": "payment-api",
        "query": 'sum(rate(http_requests_total{app="payment-api"}[5m]))',
        "start": "2026-06-04T00:00:00Z",
        "end": "2026-06-04T00:10:00Z",
        "step": "60s",
        "reason": "investigate elevated error rate",
        "max_series": 2,
    }
    args.update(overrides)
    for key, value in list(args.items()):
        if value is None:
            args.pop(key)
    return args


def _results(count: int) -> list[dict[str, Any]]:
    return [
        {
            "metric": {"app": "payment-api", "instance": f"pod-{index}"},
            "values": [[1780531200 + index, str(index)]],
        }
        for index in range(count)
    ]


@pytest.mark.asyncio
async def test_query_metrics_success_records_evidence() -> None:
    runner = FakeRunner(_results(2))

    result = await query_metrics(_args(), runner=runner)

    assert result.status == "succeeded"
    assert result.tool_name == "query_metrics"
    assert result.request_id == "req-1"
    assert result.correlation_id == "corr-1"
    assert result.data["series_count"] == 2
    assert result.data["returned_series"] == 2
    assert result.data["series"][0]["metric"]["app"] == "payment-api"
    assert result.data["series"][0]["sample_count"] == 1
    assert result.data["ref"].startswith("ev_prom_")
    assert result.audit["query_digest"] == result.data["query_digest"]
    assert result.audit["series_count"] == 2
    assert result.audit["returned_series"] == 2
    assert result.audit["truncated"] is False
    assert result.evidence_refs[0].source == "prometheus"
    assert result.evidence_refs[0].cluster_id == "prod-a"
    assert result.evidence_refs[0].namespace == "default"
    assert result.evidence_refs[0].query_digest == result.data["query_digest"]
    assert runner.calls[0]["step"] == "60s"


@pytest.mark.asyncio
async def test_query_metrics_empty_result_is_partial_without_evidence() -> None:
    result = await query_metrics(_args(), runner=FakeRunner())

    assert result.status == "partial"
    assert result.data["returned_series"] == 0
    assert "ref" not in result.data
    assert result.evidence_refs == ()


@pytest.mark.asyncio
async def test_query_metrics_missing_required_fields_returns_invalid_request() -> None:
    result = await query_metrics({"request_id": "req-2", "query": "up"}, runner=FakeRunner())

    assert result.status == "failed"
    assert result.errors[0].code == ErrorCode.INVALID_REQUEST
    assert result.errors[0].details["missing"] == ["cluster_id", "reason"]
    assert result.audit["status"] == "failed"
    assert result.audit["error_code"] == ErrorCode.INVALID_REQUEST.value


@pytest.mark.asyncio
async def test_query_metrics_guard_rejects_invalid_time_window() -> None:
    result = await query_metrics(
        _args(start="2026-06-04T00:10:00Z", end="2026-06-04T00:00:00Z"),
        runner=FakeRunner(),
    )

    assert result.status == "failed"
    assert result.errors[0].code == ErrorCode.QUERY_REJECTED
    assert result.summary == "query_metrics 查询被护栏拒绝"


@pytest.mark.asyncio
async def test_query_metrics_backend_unavailable_is_controlled_error() -> None:
    result = await query_metrics(_args(), runner=FakeRunner(error=PrometheusBackendError("down")))

    assert result.status == "failed"
    assert result.errors[0].code == ErrorCode.BACKEND_UNAVAILABLE
    assert "down" in result.errors[0].message
    assert result.audit["error_code"] == ErrorCode.BACKEND_UNAVAILABLE.value


@pytest.mark.asyncio
async def test_query_metrics_timeout_is_controlled_error() -> None:
    result = await query_metrics(_args(), runner=FakeRunner(error=PrometheusTimeoutError("slow")))

    assert result.status == "failed"
    assert result.errors[0].code == ErrorCode.TIMEOUT
    assert result.audit["error_code"] == ErrorCode.TIMEOUT.value


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type,code,summary", [
    (PrometheusBackendError, ErrorCode.BACKEND_UNAVAILABLE, "query_metrics 后端不可用"),
    (PrometheusTimeoutError, ErrorCode.TIMEOUT, "query_metrics 后端超时"),
])
@pytest.mark.parametrize("audit_broken", [False, True])
async def test_query_metrics_backend_failure_audit_is_best_effort(
    monkeypatch, error_type, code, summary, audit_broken,
) -> None:
    from toolsets import audit_log

    logs = []

    def write_log(message):
        logs.append(json.loads(message))
        if audit_broken:
            raise OSError("owned log unavailable")

    monkeypatch.setattr(audit_log.logger, "info", write_log)
    monkeypatch.setattr(audit_log.uuid, "uuid4", lambda: UUID(int=0))
    args = _args(who="reader", trigger="incident", incident_id="incident-1")
    runner = FakeRunner(error=error_type("backend failure"))
    result = await query_metrics(args, runner=runner)

    assert len(runner.calls) == 1
    assert logs == [{
        "event": "tool_audit", "audit_id": "audit-" + "0" * 32,
        "who": "reader", "what": "调用工具 query_metrics", "cluster": "prod-a",
        "namespace": "default", "trigger": "incident", "tool_level": "read",
        "tool_name": "query_metrics", "result": "failed", "incident_id": "incident-1",
    }]
    assert (result.request_id, result.correlation_id, result.tool_name) == (
        "req-1", "corr-1", "query_metrics",
    )
    assert result.status == "failed" and result.summary == summary
    assert len(result.errors) == 1
    assert (result.errors[0].code, result.errors[0].message, result.errors[0].details) == (
        code, "backend failure", {},
    )
    assert result.data == {} and result.evidence_refs == ()
    assert result.audit["actor"] == "reader"
    assert result.audit["status"] == "failed" and result.audit["error_code"] == code.value
    assert result.audit["returned_bytes"] == result.audit["returned_series"] == result.audit["series_count"] == 0
    assert result.truncated is False and result.audit["truncated"] is False


@pytest.mark.asyncio
async def test_query_metrics_truncates_to_max_series() -> None:
    result = await query_metrics(_args(max_series=1), runner=FakeRunner(_results(3)))

    assert result.status == "partial"
    assert result.truncated is True
    assert result.data["series_count"] == 3
    assert result.data["returned_series"] == 1
    assert result.audit["truncated"] is True


@pytest.mark.asyncio
async def test_mcp_prometheus_facade_routes_query_metrics() -> None:
    result = await facade.query_metrics(_args(), runner=FakeRunner(_results(1)))

    assert facade.tool_name() == "query_metrics"
    assert result.status == "succeeded"
    assert result.tool_name == "query_metrics"


def test_http_prometheus_runner_converts_iso_timestamps(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    class FakePrometheusConnect:
        def __init__(self, *, url: str, disable_ssl: bool) -> None:
            calls.append({"url": url, "disable_ssl": disable_ssl})

        def custom_query_range(self, **kwargs: Any) -> list[dict[str, Any]]:
            calls.append(kwargs)
            return []

    monkeypatch.setitem(
        sys.modules,
        "prometheus_api_client",
        SimpleNamespace(PrometheusConnect=FakePrometheusConnect),
    )

    result = facade._run_prometheus_query(
        "http://prometheus.example",
        "up",
        "2026-06-04T00:00:00Z",
        "2026-06-04T00:10:00Z",
        "60s",
    )

    assert result == []
    assert calls[0] == {"url": "http://prometheus.example", "disable_ssl": False}
    assert calls[1]["query"] == "up"
    assert calls[1]["start_time"].isoformat() == "2026-06-04T00:00:00+00:00"
    assert calls[1]["end_time"].isoformat() == "2026-06-04T00:10:00+00:00"


@pytest.mark.parametrize("legacy_env", ["AIOPS_DIAGNOSIS_CONFIG", "AIOPS_DIAGNOSIS_HOME"])
@pytest.mark.parametrize("endpoint", [None, "   ", " http://prometheus.test/explicit/// "])
def test_http_prometheus_runner_ignores_retired_config(monkeypatch, tmp_path, legacy_env, endpoint):
    config = tmp_path / "config.yaml"
    config.write_text("sre:\n  prometheus_url: http://retired.test\n", encoding="utf-8")
    for name in ("AIOPS_DIAGNOSIS_CONFIG", "AIOPS_DIAGNOSIS_HOME", "PROMETHEUS_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(legacy_env, str(config if legacy_env.endswith("CONFIG") else tmp_path))
    if endpoint is not None:
        monkeypatch.setenv("PROMETHEUS_URL", endpoint)
    calls = []

    class Client:
        def __init__(self, *, url, disable_ssl):
            calls.append(url)

        def custom_query_range(self, **kwargs):
            return []

    monkeypatch.setitem(sys.modules, "prometheus_api_client", SimpleNamespace(PrometheusConnect=Client))
    runner = facade.HttpPrometheusRunner()
    if endpoint is None or not endpoint.strip():
        with pytest.raises(PrometheusBackendError, match="未配置 PROMETHEUS_URL，无法执行查询"):
            asyncio.run(runner.query_range("up", "2026-06-04T00:00:00Z", "2026-06-04T00:10:00Z", "60s"))
        assert calls == []
    else:
        assert asyncio.run(runner.query_range(
            "up", "2026-06-04T00:00:00Z", "2026-06-04T00:10:00Z", "60s")) == []
        assert calls == ["http://prometheus.test/explicit///"]


@pytest.mark.parametrize("failure", [RuntimeError("down"), TimeoutError("deadline")])
def test_http_prometheus_runner_backend_failure(monkeypatch, failure):
    class Client:
        def __init__(self, **kwargs):
            pass

        def custom_query_range(self, **kwargs):
            raise failure

    monkeypatch.setenv("PROMETHEUS_URL", "http://prometheus.test")
    monkeypatch.setitem(sys.modules, "prometheus_api_client", SimpleNamespace(PrometheusConnect=Client))
    error = PrometheusTimeoutError if isinstance(failure, TimeoutError) else PrometheusBackendError
    message = "Prometheus 查询超时（30s）" if isinstance(failure, TimeoutError) else "Prometheus 查询失败: down"
    with pytest.raises(error, match=message):
        asyncio.run(facade.HttpPrometheusRunner().query_range(
            "up", "2026-06-04T00:00:00Z", "2026-06-04T00:10:00Z", "60s"))


@pytest.mark.asyncio
async def test_attested_payload_cannot_fall_back_to_ordinary_runner() -> None:
    runner = FakeRunner(_results(1))
    with pytest.raises(ValueError, match='source_route_unavailable'):
        await query_metrics(_args(source_request={}), runner=runner)
    assert runner.calls == []




@pytest.mark.parametrize('change', ['valid', 'wrong_ca', 'hostname', 'no_identity', 'half_identity',
                                    'bad_key_pair', 'unapproved', 'no_config', 'missing_field',
                                    'invalid_shape', 'redirect'])
def test_prometheus_runner_uses_approved_tls_material(monkeypatch, tmp_path, tls_backend, change):
    import asyncio

    origin = configure_consumer(monkeypatch, tmp_path, tls_backend, 'query_metrics', change)
    monkeypatch.setenv('PROMETHEUS_URL', origin + '/redirect' if change == 'redirect' else origin)
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setenv('NO_PROXY', '')
    runner = facade.HttpPrometheusRunner()
    def call():
        return asyncio.run(runner.query_range('up', '2026-06-04T00:00:00Z',
                                              '2026-06-04T00:10:00Z', '60s'))
    if change == 'valid':
        assert call() == []
        assert len(tls_backend.clients) == 1
        assert tls_backend.tls_paths[0].startswith('/api/v1/query_range?')
    else:
        with pytest.raises(PrometheusBackendError):
            call()
        if change != 'redirect':
            assert tls_backend.tls_paths == []
    assert tls_backend.http_paths == []


def test_prometheus_runner_http_does_not_read_tls_configuration(monkeypatch, tls_backend):
    import asyncio

    monkeypatch.setenv('PROMETHEUS_URL', tls_backend.http_origin)
    monkeypatch.setenv('AIOPS_OBSERVABILITY_CONFIG', '/must-not-be-read')
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    assert asyncio.run(facade.HttpPrometheusRunner().query_range(
        'up', '2026-06-04T00:00:00Z', '2026-06-04T00:10:00Z', '60s')) == []
    assert len(tls_backend.http_paths) == 1 and tls_backend.tls_paths == []
