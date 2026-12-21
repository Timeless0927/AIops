"""Tests for the Loki query_logs V1 facade."""

from __future__ import annotations

from dataclasses import asdict
import asyncio
import inspect
import json
import os
import pickle
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

# Shared owned-server fixture; each Module file remains independently selectable.
from test_platform_status_observability_tls import configure_consumer, tls_backend as _tls_backend  # noqa: F401

from aiops.contracts import ErrorCode
from apps.mcp_loki.facade import LokiBackendError, LokiTimeoutError, query_logs


class FakeRunner:
    def __init__(self, results: list[dict[str, Any]] | None = None, error: Exception | None = None) -> None:
        self.results = results or []
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def query_range(self, query: str, start: str, end: str, limit: int) -> list[dict[str, Any]]:
        self.calls.append({"query": query, "start": start, "end": end, "limit": limit})
        if self.error:
            raise self.error
        return self.results


def _args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "request_id": "req-1",
        "correlation_id": "corr-1",
        "cluster_id": "prod-a",
        "namespace": "default",
        "query": '{app="api"}',
        "time_range": {
            "type": "absolute",
            "value": "2026-06-04T00:00:00Z/2026-06-04T00:10:00Z",
        },
        "reason": "investigate incident",
        "response_mode": "summary_samples",
        "max_lines": 2,
        "sample_size": 1,
    }
    args.update(overrides)
    for key, value in list(args.items()):
        if value is None:
            args.pop(key)
    return args


def _results(count: int) -> list[dict[str, Any]]:
    return [
        {
            "stream": {"app": "api", "namespace": "default"},
            "values": [[str(1780531200000000000 + index), f"error line {index}"] for index in range(count)],
        }
    ]


@pytest.mark.asyncio
async def test_query_logs_summary_samples_success_records_evidence() -> None:
    runner = FakeRunner(_results(2))

    result = await query_logs(_args(), runner=runner)

    assert result.status == "succeeded"
    assert result.tool_name == "query_logs"
    assert result.request_id == "req-1"
    assert result.correlation_id == "corr-1"
    assert result.data["total_matched"] == 2
    assert result.data["returned_lines"] == 2
    assert len(result.data["samples"]) == 1
    assert result.data["grouped_patterns"][0]["message_template"] == "error"
    assert result.data["grouped_patterns"][0]["count"] == 2
    assert result.data["grouped_patterns"][0]["fingerprint"]
    assert result.data["grouped_patterns"][0]["first_seen"]
    assert result.data["grouped_patterns"][0]["last_seen"]
    assert result.data["grouped_patterns"][0]["sample_ref"].startswith("ev_loki_")
    assert result.audit["query_digest"] == result.data["query_digest"]
    assert result.audit["returned_lines"] == 2
    assert result.audit["total_matched"] == 2
    assert result.audit["truncated"] is False
    assert result.evidence_refs[0].source == "loki"
    assert result.evidence_refs[0].cluster_id == "prod-a"
    assert result.evidence_refs[0].query_digest == result.data["query_digest"]
    assert runner.calls[0]["limit"] == 2


@pytest.mark.asyncio
async def test_query_logs_empty_result_is_partial_without_evidence() -> None:
    result = await query_logs(_args(), runner=FakeRunner())

    assert result.status == "partial"
    assert result.data["returned_lines"] == 0
    assert "ref" not in result.data
    assert result.evidence_refs == ()


@pytest.mark.asyncio
async def test_query_logs_missing_required_fields_returns_invalid_request() -> None:
    result = await query_logs({"request_id": "req-2", "query": '{app="api"}'}, runner=FakeRunner())

    assert result.status == "failed"
    assert result.errors[0].code == ErrorCode.INVALID_REQUEST
    assert result.errors[0].details["missing"] == ["cluster_id", "time_range", "reason"]
    assert result.audit["status"] == "failed"
    assert result.audit["error_code"] == ErrorCode.INVALID_REQUEST.value


@pytest.mark.asyncio
async def test_query_logs_guard_rejects_forbidden_logql() -> None:
    result = await query_logs(_args(query='{job=~".+"}'), runner=FakeRunner())

    assert result.status == "failed"
    assert result.errors[0].code == ErrorCode.QUERY_REJECTED


@pytest.mark.asyncio
async def test_query_logs_rejects_prod_raw_page_wide_query() -> None:
    result = await query_logs(
        _args(environment="prod", response_mode="raw_page", query="{}", max_lines=10),
        runner=FakeRunner(),
    )

    assert result.status == "failed"
    assert result.errors[0].code == ErrorCode.QUERY_REJECTED
    assert result.errors[0].details["mode"] == "raw_page"


@pytest.mark.asyncio
async def test_query_logs_backend_unavailable_is_controlled_error() -> None:
    result = await query_logs(_args(), runner=FakeRunner(error=LokiBackendError("down")))

    assert result.status == "failed"
    assert result.errors[0].code == ErrorCode.BACKEND_UNAVAILABLE
    assert "down" in result.errors[0].message
    assert result.audit["error_code"] == ErrorCode.BACKEND_UNAVAILABLE.value


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type,code,summary", [
    (LokiBackendError, ErrorCode.BACKEND_UNAVAILABLE, "query_logs 后端不可用"),
    (LokiTimeoutError, ErrorCode.TIMEOUT, "query_logs 后端超时"),
])
@pytest.mark.parametrize("audit_broken", [False, True])
async def test_query_logs_backend_failure_audit_is_best_effort(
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
    result = await query_logs(args, runner=runner)

    assert len(runner.calls) == 1
    assert logs == [{
        "event": "tool_audit", "audit_id": "audit-" + "0" * 32,
        "who": "reader", "what": "调用工具 query_logs", "cluster": "prod-a",
        "namespace": "default", "trigger": "incident", "tool_level": "read",
        "tool_name": "query_logs", "result": "failed", "incident_id": "incident-1",
    }]
    assert (result.request_id, result.correlation_id, result.tool_name) == (
        "req-1", "corr-1", "query_logs",
    )
    assert result.status == "failed" and result.summary == summary
    assert len(result.errors) == 1
    assert (result.errors[0].code, result.errors[0].message, result.errors[0].details) == (
        code, "backend failure", {},
    )
    assert result.data == {} and result.evidence_refs == ()
    assert result.audit["actor"] == "reader"
    assert result.audit["status"] == "failed" and result.audit["error_code"] == code.value
    assert result.audit["returned_bytes"] == result.audit["returned_lines"] == result.audit["total_matched"] == 0
    assert result.truncated is False and result.audit["truncated"] is False


@pytest.mark.asyncio
async def test_query_logs_truncation_and_cursor_fetch_next_page() -> None:
    runner = FakeRunner(_results(3))
    first = await query_logs(_args(max_lines=2, sample_size=2), runner=runner)

    assert first.truncated is True
    assert first.next_cursor
    assert first.status == "partial"
    assert first.data["returned_lines"] == 2
    assert first.audit["truncated"] is True

    second = await query_logs(_args(max_lines=2, sample_size=2, cursor=first.next_cursor), runner=runner)

    assert second.status == "succeeded"
    assert second.truncated is False
    assert second.next_cursor is None
    assert second.data["returned_lines"] == 1
    assert second.data["samples"][0]["line"] == "error line 2"


@pytest.mark.asyncio
async def test_query_logs_ref_only_hides_samples_and_raw_lines() -> None:
    result = await query_logs(_args(response_mode="ref_only"), runner=FakeRunner(_results(1)))

    assert result.status == "succeeded"
    assert "samples" not in result.data
    assert "raw_lines" not in result.data
    assert result.data["ref"].startswith("ev_loki_")


@pytest.mark.asyncio
async def test_query_logs_query_cost_exceeded() -> None:
    result = await query_logs(
        _args(
            max_lines=1000,
            time_range={
                "type": "absolute",
                "value": "2026-06-04T00:00:00Z/2026-06-04T05:00:00Z",
            },
        ),
        runner=FakeRunner(),
    )

    assert result.status == "failed"
    assert result.errors[0].code == ErrorCode.QUERY_COST_EXCEEDED


@pytest.mark.asyncio
async def test_query_logs_envelope_is_trimmed_to_limit() -> None:
    long_results = [
        {
            "stream": {"app": "api"},
            "values": [[str(1780531200000000000 + index), "x" * 2000] for index in range(20)],
        }
    ]

    result = await query_logs(_args(max_lines=20, sample_size=20), runner=FakeRunner(long_results))

    assert result.status == "partial"
    assert result.truncated is True
    assert result.audit["status"] == "partial"
    assert len(json.dumps(asdict(result), ensure_ascii=False, default=str).encode("utf-8")) <= result.data["limits"]["max_bytes"]


@pytest.mark.asyncio
async def test_query_logs_response_mode_overrides_legacy_flags() -> None:
    result = await query_logs(
        _args(response_mode="raw_page", summary_only=True, ref_only=True),
        runner=FakeRunner(_results(1)),
    )

    assert result.status == "succeeded"
    assert result.data["response_mode"] == "raw_page"
    assert result.data["raw_lines"][0]["line"] == "error line 0"
    assert "samples" not in result.data


@pytest.mark.asyncio
async def test_query_logs_response_mode_ref_only_and_summary_only() -> None:
    ref_only = await query_logs(_args(response_mode="ref_only"), runner=FakeRunner(_results(1)))
    summary_only = await query_logs(_args(response_mode="summary_only"), runner=FakeRunner(_results(1)))

    assert ref_only.status == "succeeded"
    assert "samples" not in ref_only.data
    assert "raw_lines" not in ref_only.data
    assert summary_only.status == "succeeded"
    assert summary_only.data["samples"] == []
    assert "raw_lines" not in summary_only.data


@pytest.mark.asyncio
async def test_query_logs_sample_size_default_and_cap() -> None:
    default_args = _args(max_lines=30)
    default_args.pop("sample_size")
    default_result = await query_logs(default_args, runner=FakeRunner(_results(30)))
    assert default_result.data["limits"]["sample_size"] == 20
    assert len(default_result.data["samples"]) == 20

    capped_result = await query_logs(_args(max_lines=100, sample_size=99), runner=FakeRunner(_results(80)))
    assert capped_result.data["limits"]["sample_size"] == 50
    assert len(capped_result.data["samples"]) == 50


def _lm_record(name, value):
    """Optional offline parent/candidate observation; ordinary pytest needs no env."""
    report = os.environ.get("AIOPS_LM_OBSERVATIONS")
    if report:
        with Path(report).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"case": name, "value": value}, sort_keys=True) + "\n")


def _lm_http_transport(monkeypatch, raw, *, status=200, timeout=False):
    import httpx

    requests = []
    client_type = httpx.AsyncClient

    def exchange(request):
        requests.append({"method": request.method, "path": request.url.path,
                         "query": list(request.url.params.multi_items()),
                         "headers": list(request.headers.multi_items()),
                         "body": request.content.hex(), "timeout": request.extensions["timeout"]})
        if timeout:
            raise httpx.ReadTimeout("offline timeout", request=request)
        return httpx.Response(status, content=raw, request=request)

    def client(**kwargs):
        return client_type(transport=httpx.MockTransport(exchange), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return requests


@pytest.mark.parametrize("kind", ["normal", "empty", "http", "timeout", "invalid_json",
                                  "nonlist", "scalar", "data_nonmapping"])
def test_loki_backend_public_parent_candidate_equivalence(monkeypatch, kind):
    from apps.mcp_loki.facade import HttpLokiRunner, LokiTimeoutError

    monkeypatch.setenv("LOKI_URL", "http://loki.test/prefix///")
    raw = {"normal": b'{"data":{"result":[{"stream":{"app":"api"},"values":[["7","line"]]}]}}',
           "empty": b'{"data":{"result":[]}}', "invalid_json": b'{',
           "nonlist": b'{"data":{"result":{}}}', "scalar": b'null',
           "data_nonmapping": b'{"data":[]}'}.get(kind, b'{"data":{"result":[]}}')
    sent = _lm_http_transport(monkeypatch, raw, status=503 if kind == "http" else 200,
                             timeout=kind == "timeout")
    query, start, end = '{app="api"} |= "a b"', "2026-06-04T00:00:00.123Z", "2026-06-04T00:10:00Z"
    try:
        rows = asyncio.run(HttpLokiRunner().query_range(query, start, end, 17))
    except LokiBackendError as exc:
        assert kind in {"http", "timeout", "invalid_json", "nonlist"}
        assert type(exc) is (LokiTimeoutError if kind == "timeout" else LokiBackendError)
        assert exc.__class__.__module__ == "apps.mcp_loki.facade"
        expected = {"http": "Loki 查询失败:", "timeout": "Loki 查询超时（30s）",
                    "invalid_json": "Loki 响应解析失败:", "nonlist": "Loki 响应格式不合法"}
        assert str(exc).startswith(expected[kind])
        outcome = {"error": type(exc).__qualname__, "module": type(exc).__module__, "message": str(exc)}
    else:
        assert kind in {"normal", "empty", "scalar", "data_nonmapping"}
        assert rows == ([{"stream": {"app": "api"}, "values": [["7", "line"]]}] if kind == "normal" else [])
        outcome = {"rows": rows}
    assert len(sent) == 1
    assert sent[0]["method"] == "GET" and sent[0]["path"] == "/prefix/loki/api/v1/query_range"
    assert sent[0]["body"] == ""
    assert dict(sent[0]["query"]) == dict(query=query, start=start, end=end, limit="17", direction="backward")
    assert sent[0]["timeout"] == dict(connect=30, read=30, write=30, pool=30)
    _lm_record("http:" + kind, {"sent": sent, "outcome": outcome})


def test_loki_backend_public_identity_and_pickle():
    from apps.mcp_loki.facade import HttpLokiRunner, LokiRunner, LokiTimeoutError

    observed = {}
    for cls in (HttpLokiRunner, LokiRunner, LokiBackendError, LokiTimeoutError):
        assert cls.__module__ == "apps.mcp_loki.facade"
        assert cls.__qualname__ == cls.__name__
        assert pickle.loads(pickle.dumps(cls)) is cls
        observed[cls.__name__] = pickle.dumps(cls).hex()
    assert issubclass(LokiTimeoutError, LokiBackendError)
    assert inspect.signature(HttpLokiRunner).parameters['source'].default is None
    assert list(inspect.signature(HttpLokiRunner.query_range).parameters) == ["self", "query", "start", "end", "limit"]
    for cls in (HttpLokiRunner, LokiRunner):
        method = cls.query_range
        assert method.__module__ == "apps.mcp_loki.facade"
        assert method.__qualname__ == cls.__name__ + ".query_range"
        assert inspect.iscoroutinefunction(method)
        assert pickle.loads(pickle.dumps(method)) is method
        observed[cls.__name__ + ".query_range"] = {
            "signature": str(inspect.signature(method)), "pickle": pickle.dumps(method).hex()}
    runner = HttpLokiRunner()
    restored = pickle.loads(pickle.dumps(runner))
    assert type(restored) is HttpLokiRunner and restored.__dict__ == runner.__dict__ == {'source':None}
    bound = pickle.loads(pickle.dumps(runner.query_range))
    assert type(bound.__self__) is HttpLokiRunner and bound.__func__ is HttpLokiRunner.query_range
    observed["instance"] = pickle.dumps(runner).hex()
    observed["bound_method"] = pickle.dumps(runner.query_range).hex()
    for cls in (LokiBackendError, LokiTimeoutError):
        error = cls("public error")
        result = pickle.loads(pickle.dumps(error))
        assert type(result) is cls and result.args == ("public error",)
        observed[cls.__name__ + ":instance"] = pickle.dumps(error).hex()
    _lm_record("identity", observed)


@pytest.mark.parametrize("legacy_env", ["AIOPS_DIAGNOSIS_CONFIG", "AIOPS_DIAGNOSIS_HOME"])
@pytest.mark.parametrize("endpoint", [None, "   ", " http://loki.test/explicit/// "])
def test_loki_backend_ignores_retired_config(monkeypatch, tmp_path, legacy_env, endpoint):
    from apps.mcp_loki.facade import HttpLokiRunner

    config = tmp_path / "config.yaml"
    config.write_text("sre:\n  loki_url: http://retired.test\n", encoding="utf-8")
    for name in ("AIOPS_DIAGNOSIS_CONFIG", "AIOPS_DIAGNOSIS_HOME", "LOKI_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(legacy_env, str(config if legacy_env.endswith("CONFIG") else tmp_path))
    if endpoint is not None:
        monkeypatch.setenv("LOKI_URL", endpoint)
    sent = _lm_http_transport(monkeypatch, b'{"data":{"result":[]}}')
    if endpoint is None or not endpoint.strip():
        with pytest.raises(LokiBackendError, match="未配置 LOKI_URL，无法执行查询"):
            asyncio.run(HttpLokiRunner().query_range("{}", "start", "end", 1))
        assert sent == []
    else:
        assert asyncio.run(HttpLokiRunner().query_range("{}", "start", "end", 1)) == []
        assert len(sent) == 1 and sent[0]["path"] == "/explicit/loki/api/v1/query_range"
        assert dict(sent[0]["headers"])["host"] == "loki.test"




@pytest.mark.parametrize('change', ['valid', 'wrong_ca', 'hostname', 'no_identity', 'half_identity',
                                    'bad_key_pair', 'unapproved', 'no_config', 'missing_field',
                                    'invalid_shape', 'redirect'])
def test_loki_runner_uses_approved_tls_material(monkeypatch, tmp_path, tls_backend, change):
    from apps.mcp_loki.facade import HttpLokiRunner

    origin = configure_consumer(monkeypatch, tmp_path, tls_backend, 'query_logs', change)
    monkeypatch.setenv('LOKI_URL', origin + '/redirect' if change == 'redirect' else origin)
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setenv('NO_PROXY', '')
    def call():
        return asyncio.run(HttpLokiRunner().query_range('{}', 'start', 'end', 1))
    if change == 'valid':
        assert call() == []
        assert len(tls_backend.clients) == 1
        assert tls_backend.tls_paths[0].startswith('/loki/api/v1/query_range?')
    else:
        with pytest.raises(LokiBackendError):
            call()
        if change != 'redirect':
            assert tls_backend.tls_paths == []
    assert tls_backend.http_paths == []


def test_loki_runner_http_does_not_read_tls_configuration(monkeypatch, tls_backend):
    from apps.mcp_loki.facade import HttpLokiRunner

    monkeypatch.setenv('LOKI_URL', tls_backend.http_origin)
    monkeypatch.setenv('AIOPS_OBSERVABILITY_CONFIG', '/must-not-be-read')
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    assert asyncio.run(HttpLokiRunner().query_range('{}', 'start', 'end', 1)) == []
    assert len(tls_backend.http_paths) == 1 and tls_backend.tls_paths == []
