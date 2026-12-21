"""Prometheus query tools and V1 query_metrics facade."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any
from typing import Protocol
from decimal import Decimal, InvalidOperation, localcontext
from urllib.parse import urlencode, urlsplit

from aiops.observability.query_guard import validate_promql
from aiops.contracts import ErrorCode, EvidenceRef, ToolEnvelope, ToolError
from apps.observability_runtime import configuration, load_tls

logger = logging.getLogger(__name__)
_QUERY_TIMEOUT_SECONDS = 30
_SLOW_QUERY_SECONDS = 10

_DEFAULT_MAX_SERIES = 50
_MAX_SERIES_CAP = 200
_REF_PREFIX = "ev_prom_"
TOOL_NAME = "query_metrics"


def tool_name() -> str:
    """Return the V1 Prometheus MCP tool name."""
    return TOOL_NAME


class PrometheusBackendError(RuntimeError):
    """Raised when the Prometheus backend cannot be queried."""


class PrometheusTimeoutError(PrometheusBackendError):
    """Raised when the Prometheus backend times out."""


class PrometheusRunner(Protocol):
    """Minimal runner protocol used by query_metrics."""

    async def query_range(self, query: str, start: str, end: str, step: str) -> list[dict[str, Any]]:
        """Run a Prometheus range query."""


@dataclass(frozen=True)
class QueryMetricsLimits:
    """Normalized query limits exposed in the response data."""

    max_series: int


class HttpPrometheusRunner:
    """Prometheus query_range runner with an explicit backend URL."""

    def __init__(self, *, source=None, max_series=None) -> None:
        self.source = source
        self.max_series = max_series

    async def query_range(self, query: str, start: str, end: str, step: str) -> list[dict[str, Any]]:
        if self.source is not None:
            return await self._attested_range(query, start, end, step)
        prometheus_url = os.getenv("PROMETHEUS_URL", "").strip()
        if not prometheus_url:
            raise PrometheusBackendError("未配置 PROMETHEUS_URL，无法执行查询")

        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_run_prometheus_query, prometheus_url, query, start, end, step),
                timeout=_QUERY_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            raise PrometheusTimeoutError("Prometheus 查询超时（30s）") from exc
        except PrometheusBackendError:
            raise
        except Exception as exc:
            raise PrometheusBackendError(f"Prometheus 查询失败: {exc}") from exc

    async def _attested_range(self, query, start, end, step):
        from aiops.contracts.observability_source import instant, parse, require
        from apps.observability_source import BackendRequest

        source = self.source
        a = source.authorized
        with localcontext() as context:
            context.prec = 160
            times = {key: format(Decimal(instant(value).numerator) /
                                Decimal(instant(value).denominator), 'f')
                     for key, value in (('start', start), ('end', end))}
        headers = (('accept', 'application/json'),)
        if source.route.tenant is not None:
            headers += (('x-scope-orgid', source.route.tenant),)
        request = BackendRequest('GET', source.route.origin + '/api/v1/query_range?' +
                                 urlencode(dict(query=query, **times, step=step)), headers)
        # Identity comes from request-scoped trusted authorization; every actual
        # query, window, mode, projection and HTTP field is rebuilt here.
        metadata = dict(request_spec_version=2, request_id=a['request_id'],
                        phase=a['phase'], capability=TOOL_NAME, capability_version='prometheus-query-v1',
                        mcp_method='POST', mcp_path='/query_metrics',
                        source_generation=source.route.generation,
                        backend_identity_digest=source.route.backend_identity_digest,
                        target_digest=a['target_digest'], tenant=source.route.tenant,
                        query_text=query, start=start, end=end, step_seconds=step, limit=None,
                        direction=None, mode='raw', projection=dict(max_series=self.max_series,
                        max_lines=None, sample_size=2, cursor=None, max_bytes=65536),
                        ownership_digest=a['ownership_digest'])
        response = await source.execute(request, metadata)
        if response.status != 200:
            raise PrometheusBackendError('Prometheus HTTP error')
        raw = parse(response.raw)
        require(type(raw) is dict and raw.get('status') == 'success' and
                type(raw.get('data')) is dict and raw['data'].get('resultType') == 'matrix' and
                type(raw['data'].get('result')) is list, 'backend_schema_invalid')
        results = raw['data']['result']
        for item in results:
            require(type(item) is dict and type(item.get('metric')) is dict and
                    all(type(k) is str and type(v) is str for k, v in item['metric'].items()) and
                    type(item.get('values')) is list, 'backend_schema_invalid')
            for sample in item['values']:
                require(type(sample) is list and len(sample) == 2 and
                        type(sample[0]) in (int, float) and type(sample[1]) is str,
                        'backend_schema_invalid')
                try:
                    require(Decimal(sample[1]).is_finite(), 'backend_schema_invalid')
                except InvalidOperation:
                    raise PrometheusBackendError('Invalid sample value') from None
        return results


def _parse_prometheus_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _run_prometheus_query(url: str, query: str, start: str, end: str, step: str = "60s") -> Any:
    """在线程中执行阻塞式 Prometheus 查询。"""
    try:
        from prometheus_api_client import PrometheusConnect
    except ImportError as exc:  # pragma: no cover - depends on deployment image
        raise PrometheusBackendError("缺少 prometheus_api_client 依赖，无法执行 Prometheus 查询") from exc

    options = {"disable_ssl": False}
    session = None
    if urlsplit(url).scheme == "https":
        import requests
        from urllib3.util.retry import Retry

        try:
            config = configuration(os.environ)
            if (config is None or type(config['version']) is not int or config['version'] != 1
                    or config['kind'] != TOOL_NAME):
                raise ValueError('backend_tls_configuration_unavailable')
            parsed = urlsplit(url)
            origin = parsed.scheme + '://' + parsed.netloc
            matches = [b['connection']['tls'] for b in config['backends']
                       if b['connection']['origin'] == origin]
            if len(matches) != 1 or any(matches[0][k] is None for k in ('cert_file', 'key_file')):
                raise ValueError('backend_client_identity_required')
            tls = matches[0]
            load_tls(tls)  # Validate the approved CA and key pair before any I/O.
        except (OSError, ValueError, TypeError, KeyError):
            raise PrometheusBackendError('Prometheus TLS配置不可用') from None
        session = requests.Session()
        session.verify = tls['ca_file']
        session.cert = (tls['cert_file'], tls['key_file'])
        session.trust_env = False
        session.max_redirects = 0
        options.update(session=session, retry=Retry(total=0))
    try:
        client = PrometheusConnect(url=url, **options)
        return client.custom_query_range(
            query=query,
            start_time=_parse_prometheus_timestamp(start),
            end_time=_parse_prometheus_timestamp(end),
            step=step,
            timeout=_QUERY_TIMEOUT_SECONDS,
        )
    finally:
        if session is not None:
            session.close()


def _stable_digest(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _ref_id(query_digest: str) -> str:
    return f"{_REF_PREFIX}{query_digest[:16]}"


def _error_envelope(
    *,
    request_id: str,
    correlation_id: str | None,
    status: str,
    summary: str,
    code: ErrorCode,
    message: str,
    details: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    audit: dict[str, Any] | None = None,
) -> ToolEnvelope:
    audit_payload = dict(audit or {})
    audit_payload.setdefault("status", status)
    audit_payload.setdefault("returned_bytes", len(json.dumps(data or {}, ensure_ascii=False, allow_nan=False).encode("utf-8")))
    audit_payload.setdefault("series_count", 0)
    audit_payload.setdefault("returned_series", 0)
    audit_payload.setdefault("truncated", False)
    audit_payload.setdefault("error_code", code.value)
    return ToolEnvelope(
        request_id=request_id,
        correlation_id=correlation_id,
        tool_name="query_metrics",
        status=status,
        summary=summary,
        data=data or {},
        audit=audit_payload,
        errors=(ToolError(code=code, message=message, details=details or {}),),
    )


def _base_audit(args: dict[str, Any], query_digest: str | None = None) -> dict[str, Any]:
    return {
        "actor": str(args.get("who") or args.get("user_id") or "unknown"),
        "reason": args.get("reason"),
        "cluster_id": args.get("cluster_id"),
        "namespace": args.get("namespace"),
        "query_digest": query_digest,
        "tool_name": "query_metrics",
    }


def _final_audit(
    args: dict[str, Any],
    *,
    query_digest: str,
    status: str,
    returned_bytes: int,
    series_count: int,
    returned_series: int,
    truncated: bool,
    error_code: str | None = None,
) -> dict[str, Any]:
    audit = _base_audit(args, query_digest)
    audit.update(
        {
            "status": status,
            "returned_bytes": returned_bytes,
            "series_count": series_count,
            "returned_series": returned_series,
            "truncated": truncated,
            "error_code": error_code,
        }
    )
    return audit


def _normalize_limits(args: dict[str, Any]) -> QueryMetricsLimits:
    max_series = int(args.get("max_series") or _DEFAULT_MAX_SERIES)
    if max_series <= 0:
        raise ValueError("max_series 必须大于 0")
    return QueryMetricsLimits(max_series=min(max_series, _MAX_SERIES_CAP))


def _extract_step(args: dict[str, Any]) -> str:
    step = str(args.get("step") or "60s").strip()
    if not step:
        raise ValueError("step 不能为空")
    return step


def _normalize_results(results: Any) -> list[dict[str, Any]]:
    if not isinstance(results, list):
        raise PrometheusBackendError("Prometheus 响应格式不合法")
    return [item for item in results if isinstance(item, dict)]


def _series_sample(series: dict[str, Any]) -> dict[str, Any]:
    values = series.get("values")
    sample_count = len(values) if isinstance(values, list) else 0
    first_value = values[0] if isinstance(values, list) and values else None
    last_value = values[-1] if isinstance(values, list) and values else None
    return {
        "metric": series.get("metric", {}) if isinstance(series.get("metric"), dict) else {},
        "sample_count": sample_count,
        "first_value": first_value,
        "last_value": last_value,
    }


def _build_summary(series_count: int, returned_series: int, truncated: bool) -> str:
    suffix = "，结果已截断" if truncated else ""
    if series_count == 0:
        return "Prometheus query_metrics 未返回时序"
    return f"Prometheus query_metrics 返回 {returned_series}/{series_count} 条时序{suffix}"


async def _record_query_audit(args: dict[str, Any], envelope: ToolEnvelope) -> None:
    try:
        from toolsets import audit_log

        await audit_log.record_audit(
            who=str(args.get("who") or args.get("user_id") or "unknown"),
            what="调用工具 query_metrics",
            cluster=args.get("cluster_id"),
            namespace=args.get("namespace"),
            trigger=str(args.get("trigger") or "manual"),
            tool_level="read",
            tool_name="query_metrics",
            result=envelope.status,
            incident_id=args.get("incident_id"),
        )
    except Exception:
        logger.warning("query_metrics audit failed", exc_info=True)


async def query_metrics(args: dict[str, Any], runner: PrometheusRunner | None = None, *, source=None) -> ToolEnvelope:
    """Run a bounded Prometheus query and return a V1 MCP envelope."""
    request_id = str(args.get("request_id") or "")
    if 'source_request' in args and source is None:
        raise ValueError('source_route_unavailable')
    if source is not None:
        from aiops.contracts.observability_source import require
        require(runner is None and request_id == source.authorized['request_id'], 'request_mismatch')
        allowed = {'source_request', 'remaining_seconds', 'request_id', 'correlation_id', 'cluster_id',
                   'namespace', 'service', 'reason', 'query', 'promql', 'start', 'end', 'step',
                   'max_series', 'mode', 'response_mode', 'who', 'user_id', 'trigger', 'incident_id'}
        require(set(args) <= allowed, 'request_mismatch')
        require(args.get('mode', 'raw') == args.get('response_mode', 'raw') == 'raw', 'request_mismatch')
        require('query' not in args or 'promql' not in args or args['query'] == args['promql'], 'request_mismatch')
        require(type(args.get('max_series')) is int and 0 < args['max_series'] <= _MAX_SERIES_CAP,
                'request_mismatch')
    correlation_id = args.get("correlation_id")
    if not request_id:
        request_id = f"query_metrics_{int(time.time() * 1000)}"

    required = [name for name in ("cluster_id", "reason") if not args.get(name)]
    if required:
        return _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_metrics 请求缺少必填字段",
            code=ErrorCode.INVALID_REQUEST,
            message=f"缺少必填字段: {', '.join(required)}",
            details={"missing": required},
            audit=_base_audit(args),
        )

    query = str(args.get("query") or args.get("promql") or "").strip()
    if not query:
        return _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_metrics 请求缺少 PromQL",
            code=ErrorCode.INVALID_REQUEST,
            message="query/promql 必填",
            audit=_base_audit(args),
        )

    try:
        limits = _normalize_limits(args)
        step = _extract_step(args)
        guard = await validate_promql(query=query, start=args.get("start"), end=args.get("end"),
                                      **({'exact': True} if source is not None else {}))
    except (TypeError, ValueError) as exc:
        return _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_metrics 请求参数不合法",
            code=ErrorCode.INVALID_REQUEST,
            message=str(exc),
            audit=_base_audit(args),
        )

    query_digest = _stable_digest(
        {
            "cluster_id": args.get("cluster_id"),
            "namespace": args.get("namespace"),
            "query": query,
            "start": guard.get("start"),
            "end": guard.get("end"),
            "step": step,
        }
    )

    if not guard.get("allowed"):
        return _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_metrics 查询被护栏拒绝",
            code=ErrorCode.QUERY_REJECTED,
            message=str(guard.get("message") or "PromQL 查询被拒绝"),
            details={"query": query},
            audit=_base_audit(args, query_digest),
        )

    backend = runner or HttpPrometheusRunner(source=source, max_series=limits.max_series)
    try:
        results = _normalize_results(await backend.query_range(guard["query"], guard["start"], guard["end"], step))
    except PrometheusTimeoutError as exc:
        envelope = _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_metrics 后端超时",
            code=ErrorCode.TIMEOUT,
            message=str(exc),
            audit=_final_audit(
                args,
                query_digest=query_digest,
                status="failed",
                returned_bytes=0,
                series_count=0,
                returned_series=0,
                truncated=False,
                error_code=ErrorCode.TIMEOUT.value,
            ),
        )
        await _record_query_audit(args, envelope)
        return envelope
    except PrometheusBackendError as exc:
        envelope = _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_metrics 后端不可用",
            code=ErrorCode.BACKEND_UNAVAILABLE,
            message=str(exc),
            audit=_final_audit(
                args,
                query_digest=query_digest,
                status="failed",
                returned_bytes=0,
                series_count=0,
                returned_series=0,
                truncated=False,
                error_code=ErrorCode.BACKEND_UNAVAILABLE.value,
            ),
        )
        await _record_query_audit(args, envelope)
        return envelope

    series_count = len(results)
    returned = results[: limits.max_series]
    truncated = series_count > len(returned)
    evidence_ref = EvidenceRef(
        ref_id=_ref_id(query_digest),
        source="prometheus",
        cluster_id=str(args["cluster_id"]),
        namespace=args.get("namespace"),
        service=args.get("service"),
        time_range=f"{guard['start']}/{guard['end']}",
        query_digest=query_digest,
    )
    data: dict[str, Any] = {
        "query_digest": query_digest,
        "promql": guard["query"],
        "start": guard["start"],
        "end": guard["end"],
        "step": step,
        "limits": asdict(limits),
        "series_count": series_count,
        "returned_series": len(returned),
        "series": [_series_sample(item) for item in returned],
    }
    if returned:
        data["ref"] = evidence_ref.ref_id
    returned_bytes = len(json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    status = "partial" if truncated or not returned else "succeeded"
    envelope = ToolEnvelope(
        request_id=request_id,
        correlation_id=correlation_id,
        tool_name="query_metrics",
        status=status,
        summary=_build_summary(series_count, len(returned), truncated),
        data=data,
        evidence_refs=(evidence_ref,) if returned else (),
        audit=_final_audit(
            args,
            query_digest=query_digest,
            status=status,
            returned_bytes=returned_bytes,
            series_count=series_count,
            returned_series=len(returned),
            truncated=truncated,
        ),
        truncated=truncated,
    )
    await _record_query_audit(args, envelope)
    return envelope
