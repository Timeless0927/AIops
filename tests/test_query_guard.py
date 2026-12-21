"""测试查询安全护栏。"""

from __future__ import annotations

from datetime import datetime

import pytest

from aiops.observability import query_guard


@pytest.mark.asyncio
async def test_prometheus_query_gets_default_one_hour_window() -> None:
    """未传入时间窗时应自动补最近 1 小时。"""
    result = await query_guard.validate_promql("up", None, None)

    assert result["allowed"] is True
    start = datetime.fromisoformat(result["start"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(result["end"].replace("Z", "+00:00"))
    delta_seconds = int((end - start).total_seconds())
    assert 3590 <= delta_seconds <= 3610


@pytest.mark.asyncio
async def test_loki_full_match_query_is_rejected() -> None:
    """全量匹配的 Loki 查询应被拒绝。"""
    result = await query_guard.validate_logql('{job=~".+"}', None, None, None)

    assert result["allowed"] is False
    assert "全量匹配" in result["message"]


@pytest.mark.asyncio
async def test_loki_query_gets_default_limit() -> None:
    """普通 Loki 查询应放行并补默认 limit。"""
    result = await query_guard.validate_logql('{app="api"}', None, None, None)

    assert result["allowed"] is True
    assert result["limit"] == 200



@pytest.mark.asyncio
async def test_attested_promql_preserves_all_fractional_digits() -> None:
    start = '2026-11-02T00:00:00.1234567890123456789Z'
    end = '2026-11-02T00:01:00.1234567890123456789Z'
    result = await query_guard.validate_promql(' up ', start, end, exact=True)
    assert result['allowed'] and result['start'] == start and result['end'] == end
    ordinary = await query_guard.validate_promql('up', start, end)
    assert ordinary['start'] == '2026-11-02T00:00:00Z'
    for invalid in (None, '2026-11-02T00:00:00.100Z', '2026-11-02T08:00:00+08:00'):
        with pytest.raises(ValueError):
            await query_guard.validate_promql('up', invalid, end, exact=True)


def test_attested_logql_preserves_nanoseconds_and_rejects_inexact_window():
    import asyncio
    start, end = '2026-11-02T00:00:00.123456789Z', '2026-11-02T00:01:00.123456789Z'
    def check(query='{app="api"}', left=start, right=end, limit=31):
        return asyncio.run(query_guard.validate_logql(query, left, right, limit, exact=True))
    result = check()
    assert result['allowed'] and result['start'] == start and result['end'] == end and result['limit'] == 31
    for query in ('', '{job=~".+"}', '{job=~".*"}'):
        assert not check(query=query)['allowed']
    for invalid in (None, 'now', start.replace('789Z', '7891Z'), start.replace('Z', '+00:00'),
                    '2026-11-02T00:00:00.100Z', end):
        assert not check(left=invalid)['allowed']
    for limit in (None, 0, -1, True, '31'):
        assert not check(limit=limit)['allowed']
    ordinary = asyncio.run(query_guard.validate_logql('{app="api"}', start, end, 31))
    assert ordinary['start'] == '2026-11-02T00:00:00Z'
