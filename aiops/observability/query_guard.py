"""查询安全护栏。"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

_FORBIDDEN_LOKI_PATTERNS = (
    re.compile(r'\{\s*job\s*=~\s*"\.\+"\s*\}'),
    re.compile(r'\{\s*job\s*=~\s*"\.\*"\s*\}'),
)
_DEFAULT_LOOKBACK = timedelta(hours=1)
_DEFAULT_LOKI_LIMIT = 200


def _format_timestamp(value: datetime) -> str:
    """统一输出 UTC ISO8601 时间戳。"""
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: str | None) -> datetime | None:
    """解析常见时间字符串。"""
    if value is None:
        return None

    raw = value.strip()
    if not raw:
        return None

    normalized = raw.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


async def validate_promql(query: str, start: str | None, end: str | None, *, exact: bool = False) -> dict:
    """校验 PromQL，返回规范化后的查询参数。"""
    normalized_query = (query or "").strip()
    if exact:
        # The attested path has explicit canonical instants; datetime would lose
        # sub-microsecond precision. Keep ordinary public defaults unchanged.
        from aiops.contracts.observability_source import canonical_time, instant

        canonical_time(start)
        canonical_time(end)
        return dict(allowed=bool(normalized_query) and instant(start) < instant(end),
                    query=normalized_query, start=start, end=end, message="exact window")
    if not normalized_query:
        return {
            "allowed": False,
            "query": "",
            "start": "",
            "end": "",
            "message": "PromQL 不能为空",
        }

    try:
        end_time = _parse_timestamp(end) or datetime.now(timezone.utc)
        start_time = _parse_timestamp(start) or (end_time - _DEFAULT_LOOKBACK)
    except ValueError:
        return {
            "allowed": False,
            "query": normalized_query,
            "start": start or "",
            "end": end or "",
            "message": "时间格式不合法，请使用 ISO8601 时间",
        }

    if start_time >= end_time:
        return {
            "allowed": False,
            "query": normalized_query,
            "start": _format_timestamp(start_time),
            "end": _format_timestamp(end_time),
            "message": "开始时间必须早于结束时间",
        }

    return {
        "allowed": True,
        "query": normalized_query,
        "start": _format_timestamp(start_time),
        "end": _format_timestamp(end_time),
        "message": "ok",
    }


async def validate_logql(query: str, start: str | None, end: str | None, limit: int | None, *, exact: bool = False) -> dict:
    """校验 LogQL，返回规范化后的查询参数。"""
    normalized_query = (query or "").strip()
    if exact:
        from aiops.contracts.observability_source import canonical_time, instant

        allowed = False
        try:
            canonical_time(start)
            canonical_time(end)
            allowed = (bool(normalized_query) and instant(start) < instant(end)
                       and all((instant(t) * 1_000_000_000).denominator == 1 for t in (start, end))
                       and type(limit) is int and limit > 0
                       and not any(p.search(normalized_query) for p in _FORBIDDEN_LOKI_PATTERNS))
        except (ValueError, TypeError):
            pass
        return dict(allowed=allowed, query=normalized_query, start=start, end=end,
                    limit=limit, message='exact window' if allowed else 'invalid exact LogQL request')
    if not normalized_query:
        return {
            "allowed": False,
            "query": "",
            "start": "",
            "end": "",
            "limit": _DEFAULT_LOKI_LIMIT,
            "message": "LogQL 不能为空",
        }

    if any(pattern.search(normalized_query) for pattern in _FORBIDDEN_LOKI_PATTERNS):
        return {
            "allowed": False,
            "query": normalized_query,
            "start": "",
            "end": "",
            "limit": _DEFAULT_LOKI_LIMIT,
            "message": "禁止使用 {job=~\".+\"} 这类全量匹配查询",
        }

    try:
        end_time = _parse_timestamp(end) or datetime.now(timezone.utc)
        start_time = _parse_timestamp(start) or (end_time - _DEFAULT_LOOKBACK)
    except ValueError:
        return {
            "allowed": False,
            "query": normalized_query,
            "start": start or "",
            "end": end or "",
            "limit": _DEFAULT_LOKI_LIMIT if limit is None else limit,
            "message": "时间格式不合法，请使用 ISO8601 时间",
        }

    if start_time >= end_time:
        return {
            "allowed": False,
            "query": normalized_query,
            "start": _format_timestamp(start_time),
            "end": _format_timestamp(end_time),
            "limit": _DEFAULT_LOKI_LIMIT if limit is None else limit,
            "message": "开始时间必须早于结束时间",
        }

    normalized_limit = _DEFAULT_LOKI_LIMIT if limit is None else int(limit)
    if normalized_limit <= 0:
        return {
            "allowed": False,
            "query": normalized_query,
            "start": _format_timestamp(start_time),
            "end": _format_timestamp(end_time),
            "limit": normalized_limit,
            "message": "limit 必须大于 0",
        }

    return {
        "allowed": True,
        "query": normalized_query,
        "start": _format_timestamp(start_time),
        "end": _format_timestamp(end_time),
        "limit": normalized_limit,
        "message": "ok",
    }
