"""Loki query tools and V1 query_logs facade."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from aiops.observability.query_guard import validate_logql
from aiops.contracts import ErrorCode, EvidenceRef, ToolEnvelope, ToolError
from .backend import (
    HttpLokiRunner as HttpLokiRunner,
    LokiBackendError as LokiBackendError,
    LokiRunner as LokiRunner,
    LokiTimeoutError as LokiTimeoutError,
)

logger = logging.getLogger(__name__)
_SLOW_QUERY_SECONDS = 10

_DEFAULT_MAX_LINES = 200
_DEFAULT_SAMPLE_SIZE = 20
_MAX_SAMPLE_SIZE = 50
_MAX_LINES_CAP = 1000
_MAX_RAW_PAGE_LINES = 100
_MAX_QUERY_WINDOW_SECONDS = 6 * 60 * 60
_MAX_ESTIMATED_COST = 2_000
_MAX_ENVELOPE_BYTES = 24_000
_REF_PREFIX = "ev_loki_"
TOOL_NAME = "query_logs"


def tool_name() -> str:
    """Return the V1 Loki MCP tool name."""
    return TOOL_NAME


@dataclass(frozen=True)
class QueryLogsLimits:
    """Normalized query limits exposed in the response data."""

    max_lines: int
    sample_size: int
    max_bytes: int = _MAX_ENVELOPE_BYTES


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
    audit_payload.setdefault("returned_bytes", len(json.dumps(data or {}, ensure_ascii=False, default=str).encode("utf-8")))
    audit_payload.setdefault("total_matched", 0)
    audit_payload.setdefault("returned_lines", 0)
    audit_payload.setdefault("truncated", False)
    audit_payload.setdefault("error_code", code.value)
    return ToolEnvelope(
        request_id=request_id,
        correlation_id=correlation_id,
        tool_name="query_logs",
        status=status,
        summary=summary,
        data=data or {},
        audit=audit_payload,
        errors=(ToolError(code=code, message=message, details=details or {}),),
    )


def _stable_digest(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _encode_cursor(offset: int, digest: str) -> str:
    raw = json.dumps({"offset": offset, "query_digest": digest}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: str | None, digest: str) -> int:
    if not cursor:
        return 0
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        data = json.loads(raw)
    except Exception as exc:
        raise ValueError("cursor 格式不合法") from exc
    if data.get("query_digest") != digest:
        raise ValueError("cursor 与当前查询不匹配")
    offset = int(data.get("offset", 0))
    if offset < 0:
        raise ValueError("cursor offset 不合法")
    return offset


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _resolve_time_range(time_range: Any) -> tuple[str, str, str | None]:
    if not isinstance(time_range, dict):
        raise ValueError("time_range 必须是对象")

    range_type = str(time_range.get("type") or "").strip()
    value = str(time_range.get("value") or "").strip()
    if not range_type or not value:
        raise ValueError("time_range.type 和 time_range.value 必填")

    if range_type == "absolute":
        if "/" not in value:
            raise ValueError("absolute time_range.value 必须是 start/end")
        start_raw, end_raw = value.split("/", 1)
        start_time = _parse_time(start_raw)
        end_time = _parse_time(end_raw)
    elif range_type == "relative":
        match = value.lower()
        units = {"m": "minutes", "h": "hours"}
        if len(match) < 2 or match[-1] not in units:
            raise ValueError("relative time_range.value 仅支持 Nm 或 Nh")
        amount = int(match[:-1])
        if amount <= 0:
            raise ValueError("relative time_range.value 必须大于 0")
        end_time = datetime.now(timezone.utc).replace(microsecond=0)
        start_time = end_time - timedelta(**{units[match[-1]]: amount})
    else:
        raise ValueError("time_range.type 仅支持 absolute 或 relative")

    if start_time >= end_time:
        raise ValueError("time_range start 必须早于 end")
    if (end_time - start_time).total_seconds() > _MAX_QUERY_WINDOW_SECONDS:
        raise OverflowError("查询时间窗口超过 6 小时")
    return _format_timestamp(start_time), _format_timestamp(end_time), f"{range_type}:{value}"


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _normalize_mode(args: dict[str, Any]) -> str:
    mode = str(args.get("response_mode") or args.get("mode") or "").strip()
    if not mode:
        if args.get("raw_page"):
            mode = "raw_page"
        elif args.get("ref_only"):
            mode = "ref_only"
        elif args.get("summary_only"):
            mode = "summary_only"
        else:
            mode = "summary_samples"
    if mode not in {"summary_only", "summary_samples", "raw_page", "ref_only"}:
        raise ValueError("mode 必须是 summary_only、summary_samples、raw_page 或 ref_only")
    return mode


def _normalize_limits(args: dict[str, Any], mode: str) -> QueryLogsLimits:
    max_lines = int(args.get("max_lines") or _DEFAULT_MAX_LINES)
    sample_size = int(args.get("sample_size") or args.get("summary_samples") or _DEFAULT_SAMPLE_SIZE)
    if max_lines <= 0:
        raise ValueError("max_lines 必须大于 0")
    if sample_size < 0:
        raise ValueError("sample_size 不能小于 0")
    max_lines = min(max_lines, _MAX_LINES_CAP)
    if mode == "raw_page":
        max_lines = min(max_lines, _MAX_RAW_PAGE_LINES)
    sample_size = min(sample_size, _MAX_SAMPLE_SIZE, max_lines)
    return QueryLogsLimits(max_lines=max_lines, sample_size=sample_size)


def _query_cost(start: str, end: str, max_lines: int, cursor_offset: int) -> int:
    duration_seconds = int((_parse_time(end) - _parse_time(start)).total_seconds())
    window_units = max(1, duration_seconds // 60)
    return window_units * max_lines + cursor_offset


def _requires_scoped_query(query: str) -> bool:
    compact = query.replace(" ", "")
    return compact in {"{}", "{namespace=~\".*\"}", "{namespace=~\".+\"}", "{pod=~\".*\"}", "{pod=~\".+\"}"}


def _extract_lines(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    for stream in results:
        labels = stream.get("stream", {}) if isinstance(stream, dict) else {}
        values = stream.get("values", []) if isinstance(stream, dict) else []
        if not isinstance(values, list):
            continue
        for item in values:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            lines.append(
                {
                    "ts": str(item[0]),
                    "line": str(item[1]),
                    "labels": labels if isinstance(labels, dict) else {},
                }
            )
    return lines


def _line_ref(query_digest: str, line: dict[str, Any]) -> str:
    return f"{_REF_PREFIX}{_stable_digest({'query_digest': query_digest, 'ts': line['ts'], 'line': line['line']})[:16]}"


def _fingerprint(pattern: str) -> str:
    return hashlib.sha256(pattern.encode("utf-8")).hexdigest()[:16]


def _group_patterns(lines: list[dict[str, Any]], query_digest: str) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for item in lines:
        line = item["line"].strip()
        if not line:
            key = "<empty>"
        elif "error" in line.lower():
            key = "error"
        elif "warn" in line.lower():
            key = "warning"
        else:
            key = line[:80]
        current = groups.setdefault(
            key,
            {
                "fingerprint": _fingerprint(key),
                "pattern": key,
                "message_template": key,
                "count": 0,
                "first_seen": item["ts"],
                "last_seen": item["ts"],
                "sample_ref": _line_ref(query_digest, item),
            },
        )
        current["count"] += 1
        current["first_seen"] = min(current["first_seen"], item["ts"])
        current["last_seen"] = max(current["last_seen"], item["ts"])
    return [
        group
        for group in sorted(
            groups.values(),
            key=lambda row: (-int(row["count"]), str(row["message_template"])),
        )[:10]
    ]


def _build_summary(mode: str, lines: list[dict[str, Any]], truncated: bool) -> str:
    suffix = "，结果已截断" if truncated else ""
    if mode == "ref_only":
        return f"Loki query_logs 返回引用，匹配 {len(lines)} 行{suffix}"
    if not lines:
        return "Loki query_logs 未返回日志行"
    return f"Loki query_logs 匹配 {len(lines)} 行{suffix}"


def _ref_id(query_digest: str, offset: int) -> str:
    return f"{_REF_PREFIX}{query_digest[:16]}_{offset}"


def _trim_envelope(envelope: ToolEnvelope) -> ToolEnvelope:
    if len(json.dumps(asdict(envelope), ensure_ascii=False, default=str).encode("utf-8")) <= _MAX_ENVELOPE_BYTES:
        return envelope

    data = dict(envelope.data)
    audit = dict(envelope.audit)
    while data.get("samples"):
        data["samples"] = data["samples"][:-1]
        audit["status"] = "partial"
        audit["returned_bytes"] = len(json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"))
        audit["returned_lines"] = len(data.get("samples", []))
        audit["truncated"] = True
        trimmed = ToolEnvelope(
            request_id=envelope.request_id,
            correlation_id=envelope.correlation_id,
            tool_name=envelope.tool_name,
            status="partial",
            summary=envelope.summary,
            data=data,
            evidence_refs=envelope.evidence_refs,
            audit=audit,
            truncated=True,
            next_cursor=envelope.next_cursor,
            errors=envelope.errors,
        )
        if len(json.dumps(asdict(trimmed), ensure_ascii=False, default=str).encode("utf-8")) <= _MAX_ENVELOPE_BYTES:
            return trimmed

    data.pop("raw_lines", None)
    audit["status"] = "partial"
    audit["returned_bytes"] = len(json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"))
    audit["returned_lines"] = int(data.get("returned_lines") or 0)
    audit["truncated"] = True
    return ToolEnvelope(
        request_id=envelope.request_id,
        correlation_id=envelope.correlation_id,
        tool_name=envelope.tool_name,
        status="partial",
        summary=envelope.summary,
        data=data,
        evidence_refs=envelope.evidence_refs,
        audit=audit,
        truncated=True,
        next_cursor=envelope.next_cursor,
        errors=envelope.errors,
    )


def _base_audit(args: dict[str, Any], query_digest: str | None = None) -> dict[str, Any]:
    return {
        "actor": str(args.get("who") or args.get("user_id") or "unknown"),
        "reason": args.get("reason"),
        "cluster_id": args.get("cluster_id"),
        "namespace": args.get("namespace"),
        "query_digest": query_digest,
        "tool_name": "query_logs",
    }


def _final_audit(
    args: dict[str, Any],
    *,
    query_digest: str,
    status: str,
    returned_bytes: int,
    total_matched: int,
    returned_lines: int,
    truncated: bool,
    error_code: str | None = None,
) -> dict[str, Any]:
    audit = _base_audit(args, query_digest)
    audit.update(
        {
            "status": status,
            "returned_bytes": returned_bytes,
            "total_matched": total_matched,
            "returned_lines": returned_lines,
            "truncated": truncated,
            "error_code": error_code,
        }
    )
    return audit


async def _record_query_audit(args: dict[str, Any], envelope: ToolEnvelope) -> None:
    try:
        from toolsets import audit_log

        await audit_log.record_audit(
            who=str(args.get("who") or args.get("user_id") or "unknown"),
            what="调用工具 query_logs",
            cluster=args.get("cluster_id"),
            namespace=args.get("namespace"),
            trigger=str(args.get("trigger") or "manual"),
            tool_level="read",
            tool_name="query_logs",
            result=envelope.status,
            incident_id=args.get("incident_id"),
        )
    except Exception:
        logger.warning("query_logs audit failed", exc_info=True)


def _exact_inputs(args):
    """Normalize only the supported, explicit attested raw-page inputs."""
    from aiops.contracts.observability_source import canonical_time, instant, require

    allowed = {'source_request', 'remaining_seconds', 'request_id', 'correlation_id', 'cluster_id',
               'namespace', 'service', 'reason', 'query', 'logql', 'start', 'end', 'time_range',
               'limit', 'max_lines', 'mode', 'response_mode', 'raw_page', 'ref_only', 'summary_only',
               'sample_size', 'summary_samples', 'cursor', 'who', 'user_id', 'trigger',
               'incident_id', 'environment'}
    require(set(args) <= allowed, 'request_mismatch')
    require('query' not in args or 'logql' not in args or args['query'] == args['logql'], 'query_alias_mismatch')
    query = args.get('query', args.get('logql'))
    require(type(query) is str and bool(query.strip()), 'invalid_query')
    for key in ('mode', 'response_mode'):
        require(key not in args or args[key] == 'raw_page', 'unsupported_mode')
    for key, value in (('raw_page', True), ('ref_only', False), ('summary_only', False)):
        require(key not in args or args[key] is value, 'mode_alias_mismatch')
    require(any(key in args for key in ('mode', 'response_mode', 'raw_page')), 'explicit_mode_required')
    require(args.get('cursor') is None, 'unsupported_cursor')
    require(all(args.get(key) is None or type(args[key]) is int and args[key] == 0
                for key in ('sample_size', 'summary_samples')), 'unsupported_sampling')
    require('sample_size' not in args or 'summary_samples' not in args or
            args['sample_size'] == args['summary_samples'], 'sample_alias_mismatch')
    limit = args.get('max_lines', args.get('limit'))
    require(type(limit) is int and 0 < limit <= _MAX_RAW_PAGE_LINES, 'unsupported_limit')
    require('max_lines' not in args or 'limit' not in args or
            type(args['limit']) is int and args['limit'] == limit, 'limit_alias_mismatch')
    start, end = args.get('start'), args.get('end')
    if 'time_range' in args:
        tr = args['time_range']
        require(type(tr) is dict and set(tr) == {'type', 'value'} and tr['type'] == 'absolute'
                and type(tr['value']) is str and tr['value'].count('/') == 1, 'absolute_window_required')
        left, right = tr['value'].split('/')
        require(('start' not in args or start == left) and ('end' not in args or end == right),
                'window_alias_mismatch')
        start, end = left, right
    canonical_time(start)
    canonical_time(end)
    require(all((instant(t) * 1_000_000_000).denominator == 1 for t in (start, end)), 'inexact_nanoseconds')
    duration = instant(end) - instant(start)
    require(0 < duration <= _MAX_QUERY_WINDOW_SECONDS, 'invalid_window')
    require(max(1, duration / 60) * limit <= _MAX_ESTIMATED_COST, 'query_cost_exceeded')
    return query.strip(), start, end, f'absolute:{start}/{end}', QueryLogsLimits(limit, 0)


async def query_logs(args: dict[str, Any], runner: LokiRunner | None = None, *, source=None) -> ToolEnvelope:
    """Run a bounded Loki query and return a V1 MCP envelope."""
    request_id = str(args.get("request_id") or "")
    if 'source_request' in args and source is None:
        raise ValueError('source_route_unavailable')
    if source is not None:
        from aiops.contracts.observability_source import require
        require(runner is None and request_id == source.authorized['request_id'], 'request_mismatch')
    correlation_id = args.get("correlation_id")
    if not request_id:
        request_id = f"query_logs_{int(time.time() * 1000)}"

    required = [name for name in (("cluster_id", "reason") if source is not None else
                                ("cluster_id", "time_range", "reason")) if not args.get(name)]
    if required:
        return _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_logs 请求缺少必填字段",
            code=ErrorCode.INVALID_REQUEST,
            message=f"缺少必填字段: {', '.join(required)}",
            details={"missing": required},
            audit=_base_audit(args),
        )

    query = str(args.get("query") or args.get("logql") or "").strip()
    if not query:
        return _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_logs 请求缺少 LogQL",
            code=ErrorCode.INVALID_REQUEST,
            message="query/logql 必填",
            audit=_base_audit(args),
        )

    try:
        if source is not None:
            query, start, end, evidence_time_range, limits = _exact_inputs(args)
            mode = 'raw_page'
        else:
            mode = _normalize_mode(args)
            limits = _normalize_limits(args, mode)
            start, end, evidence_time_range = _resolve_time_range(args.get("time_range"))
    except OverflowError as exc:
        return _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_logs 查询成本超过限制",
            code=ErrorCode.QUERY_COST_EXCEEDED,
            message=str(exc),
            audit=_base_audit(args),
        )
    except (TypeError, ValueError) as exc:
        return _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_logs 请求参数不合法",
            code=ErrorCode.INVALID_REQUEST,
            message=str(exc),
            audit=_base_audit(args),
        )

    query_digest = _stable_digest(
        {
            "cluster_id": args.get("cluster_id"),
            "namespace": args.get("namespace"),
            "query": query,
            "start": start,
            "end": end,
        }
    )

    try:
        cursor_offset = _decode_cursor(args.get("cursor"), query_digest)
    except ValueError as exc:
        return _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_logs cursor 不合法",
            code=ErrorCode.INVALID_REQUEST,
            message=str(exc),
            audit=_base_audit(args, query_digest),
        )

    if args.get("environment") == "prod" and mode == "raw_page" and _requires_scoped_query(query):
        return _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_logs 拒绝 prod raw_page 宽查询",
            code=ErrorCode.QUERY_REJECTED,
            message="prod raw_page 必须使用明确 label scope",
            details={"mode": mode, "environment": "prod"},
            audit=_base_audit(args, query_digest),
        )

    guard = await validate_logql(query=query, start=start, end=end, limit=limits.max_lines,
                                 **({'exact': True} if source is not None else {}))
    if not guard.get("allowed"):
        return _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_logs 查询被护栏拒绝",
            code=ErrorCode.QUERY_REJECTED,
            message=str(guard.get("message") or "LogQL 查询被拒绝"),
            details={"query": query},
            audit=_base_audit(args, query_digest),
        )

    estimated_cost = 0 if source is not None else _query_cost(start, end, limits.max_lines, cursor_offset)
    if estimated_cost > _MAX_ESTIMATED_COST:
        return _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_logs 查询成本超过限制",
            code=ErrorCode.QUERY_COST_EXCEEDED,
            message="查询窗口、max_lines 或 cursor 过大",
            details={"estimated_cost": estimated_cost, "max_cost": _MAX_ESTIMATED_COST},
            audit=_base_audit(args, query_digest),
        )

    backend = runner or HttpLokiRunner(source=source)
    try:
        results = await backend.query_range(guard["query"], guard["start"], guard["end"], guard["limit"])
    except LokiTimeoutError as exc:
        envelope = _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_logs 后端超时",
            code=ErrorCode.TIMEOUT,
            message=str(exc),
            audit=_final_audit(
                args,
                query_digest=query_digest,
                status="failed",
                returned_bytes=0,
                total_matched=0,
                returned_lines=0,
                truncated=False,
                error_code=ErrorCode.TIMEOUT.value,
            ),
        )
        await _record_query_audit(args, envelope)
        return envelope
    except LokiBackendError as exc:
        envelope = _error_envelope(
            request_id=request_id,
            correlation_id=correlation_id,
            status="failed",
            summary="query_logs 后端不可用",
            code=ErrorCode.BACKEND_UNAVAILABLE,
            message=str(exc),
            audit=_final_audit(
                args,
                query_digest=query_digest,
                status="failed",
                returned_bytes=0,
                total_matched=0,
                returned_lines=0,
                truncated=False,
                error_code=ErrorCode.BACKEND_UNAVAILABLE.value,
            ),
        )
        await _record_query_audit(args, envelope)
        return envelope

    all_lines = _extract_lines(results)
    page_lines = all_lines[cursor_offset : cursor_offset + limits.max_lines]
    has_more = cursor_offset + limits.max_lines < len(all_lines)
    next_cursor = _encode_cursor(cursor_offset + limits.max_lines, query_digest) if has_more else None
    evidence_ref = EvidenceRef(
        ref_id=_ref_id(query_digest, cursor_offset),
        source="loki",
        cluster_id=str(args["cluster_id"]),
        namespace=args.get("namespace"),
        service=args.get("service"),
        time_range=evidence_time_range,
        query_digest=query_digest,
        cursor=args.get("cursor"),
    )

    raw_lines = page_lines if mode == "raw_page" else []
    samples = page_lines[: limits.sample_size] if mode == "summary_samples" else []
    data: dict[str, Any] = {
        "query_digest": query_digest,
        "response_mode": mode,
        "mode": mode,
        "limits": asdict(limits),
        "total_matched": len(all_lines),
        "returned_lines": len(page_lines),
        "line_count": len(page_lines),
        "grouped_patterns": _group_patterns(page_lines, query_digest),
    }
    if page_lines:
        data["ref"] = evidence_ref.ref_id
    if mode == "summary_samples":
        data["samples"] = samples
    elif mode == "raw_page":
        data["raw_lines"] = raw_lines
    elif mode == "summary_only":
        data["samples"] = []

    returned_bytes = len(json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"))
    status = "partial" if has_more or not page_lines else "succeeded"
    envelope = ToolEnvelope(
        request_id=request_id,
        correlation_id=correlation_id,
        tool_name="query_logs",
        status=status,
        summary=_build_summary(mode, page_lines, has_more),
        data=data,
        evidence_refs=(evidence_ref,) if page_lines else (),
        audit=_final_audit(
            args,
            query_digest=query_digest,
            status=status,
            returned_bytes=returned_bytes,
            total_matched=len(all_lines),
            returned_lines=len(page_lines),
            truncated=has_more,
        ),
        truncated=has_more,
        next_cursor=next_cursor,
    )
    envelope = _trim_envelope(envelope)
    if source is not None and len(json.dumps(asdict(envelope), ensure_ascii=False,
                                            default=str).encode('utf-8')) > _MAX_ENVELOPE_BYTES:
        envelope = _error_envelope(request_id=request_id, correlation_id=None, status='failed',
                                   summary='query_logs 最终内容超过限制', code=ErrorCode.QUERY_COST_EXCEEDED,
                                   message='final_loki_content_limit')
    await _record_query_audit(args, envelope)
    return envelope
