"""Loki backend configuration, HTTP queries and public runner errors."""

from __future__ import annotations

import os
import re
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit

from apps.observability_runtime import configuration, load_tls

_QUERY_TIMEOUT_SECONDS = 30


class LokiBackendError(RuntimeError):
    """Raised when the Loki backend cannot be queried."""


class LokiTimeoutError(LokiBackendError):
    """Raised when the Loki backend times out."""


class LokiRunner(Protocol):
    """Minimal runner protocol used by query_logs."""

    async def query_range(self, query: str, start: str, end: str, limit: int) -> list[dict[str, Any]]:
        """Run a Loki query_range request."""


class HttpLokiRunner:
    """HTTP Loki query_range runner with lazy optional dependency import."""

    def __init__(self, *, source=None) -> None:
        self.source = source

    async def query_range(self, query: str, start: str, end: str, limit: int) -> list[dict[str, Any]]:
        if self.source is not None:
            return await self._attested_range(query, start, end, limit)
        loki_url = os.getenv("LOKI_URL", "").strip()
        if not loki_url:
            raise LokiBackendError("未配置 LOKI_URL，无法执行查询")

        try:
            import httpx
        except ImportError as exc:  # pragma: no cover - depends on deployment image
            raise LokiBackendError("缺少 httpx 依赖，无法执行 Loki 查询") from exc

        params = {
            "query": query,
            "start": start,
            "end": end,
            "limit": limit,
            "direction": "backward",
        }

        options = {"timeout": _QUERY_TIMEOUT_SECONDS}
        if urlsplit(loki_url).scheme == 'https':
            try:
                config = configuration(os.environ)
                if (config is None or type(config['version']) is not int or config['version'] != 1
                        or config['kind'] != 'query_logs'):
                    raise ValueError('backend_tls_configuration_unavailable')
                parsed = urlsplit(loki_url)
                origin = parsed.scheme + '://' + parsed.netloc
                matches = [b['connection']['tls'] for b in config['backends']
                           if b['connection']['origin'] == origin]
                if len(matches) != 1 or any(matches[0][k] is None for k in ('cert_file', 'key_file')):
                    raise ValueError('backend_client_identity_required')
                options.update(verify=load_tls(matches[0]), trust_env=False)
            except (OSError, ValueError, TypeError, KeyError):
                raise LokiBackendError('Loki TLS配置不可用') from None
        try:
            async with httpx.AsyncClient(**options) as client:
                response = await client.get(
                    f"{loki_url.rstrip('/')}/loki/api/v1/query_range",
                    params=params,
                )
                response.raise_for_status()
                payload = response.json()
        except httpx.TimeoutException as exc:
            raise LokiTimeoutError("Loki 查询超时（30s）") from exc
        except httpx.HTTPError as exc:
            raise LokiBackendError(f"Loki 查询失败: {exc}") from exc
        except Exception as exc:
            raise LokiBackendError(f"Loki 响应解析失败: {exc}") from exc

        data = payload.get("data", {}) if isinstance(payload, dict) else {}
        results = data.get("result", []) if isinstance(data, dict) else []
        if not isinstance(results, list):
            raise LokiBackendError("Loki 响应格式不合法")
        return results

    async def _attested_range(self, query, start, end, limit):
        from aiops.contracts.observability_source import instant, parse, require
        from apps.observability_source import BackendRequest

        source = self.source
        a = source.authorized
        times = {}
        for key, value in (('start', start), ('end', end)):
            ns = instant(value) * 1_000_000_000
            require(ns.denominator == 1, 'inexact_nanoseconds')
            times[key] = str(ns.numerator)
        require(type(limit) is int and 0 < limit <= 100, 'unsupported_limit')
        headers = (('accept', 'application/json'),)
        if source.route.tenant is not None:
            headers += (('x-scope-orgid', source.route.tenant),)
        request = BackendRequest('GET', source.route.origin + '/loki/api/v1/query_range?' +
                                 urlencode(dict(query=query, **times, limit=limit, direction='backward')),
                                 headers)
        # Only identity/target/ownership come from trusted assembly. Execution
        # inputs and HTTP fields are independently described by the shared owner.
        metadata = dict(request_spec_version=2, request_id=a['request_id'],
                        phase=a['phase'], capability='query_logs', capability_version='loki-query-v1',
                        mcp_method='POST', mcp_path='/query_logs',
                        source_generation=source.route.generation,
                        backend_identity_digest=source.route.backend_identity_digest,
                        target_digest=a['target_digest'], tenant=source.route.tenant,
                        query_text=query, start=start, end=end, step_seconds=None, limit=limit,
                        direction='backward', mode='raw_page', projection=dict(max_series=None,
                        max_lines=limit, sample_size=None, cursor=None, max_bytes=65536),
                        ownership_digest=a['ownership_digest'])
        response = await source.execute(request, metadata)
        if response.status != 200:
            raise LokiBackendError(f'Loki HTTP {response.status}')
        try:
            payload = parse(response.raw)
            require(type(payload) is dict and payload.get('status') == 'success', 'invalid_loki_response')
            data = payload.get('data')
            require(type(data) is dict and data.get('resultType') == 'streams', 'invalid_loki_response')
            results = data.get('result')
            require(type(results) is list, 'invalid_loki_response')
            count = 0
            for stream in results:
                require(type(stream) is dict and set(stream) == {'stream', 'values'}, 'invalid_loki_stream')
                labels, values = stream['stream'], stream['values']
                require(type(labels) is dict and all(type(k) is str and type(v) is str
                        for k, v in labels.items()) and type(values) is list, 'invalid_loki_stream')
                for row in values:
                    require(type(row) is list and len(row) == 2 and type(row[0]) is str
                            and re.fullmatch(r'0|[1-9][0-9]*', row[0]) is not None
                            and type(row[1]) is str, 'invalid_loki_value')
                    count += 1
            require(count <= limit, 'loki_limit_exceeded')
        except (ValueError, TypeError) as exc:
            raise LokiBackendError(f'Loki 响应格式不合法: {exc}') from exc
        return results


# Preserve the established facade import and pickle identities without a cycle.
LokiBackendError.__module__ = "apps.mcp_loki.facade"
LokiTimeoutError.__module__ = "apps.mcp_loki.facade"
LokiRunner.__module__ = "apps.mcp_loki.facade"
LokiRunner.query_range.__module__ = "apps.mcp_loki.facade"
HttpLokiRunner.__module__ = "apps.mcp_loki.facade"
HttpLokiRunner.query_range.__module__ = "apps.mcp_loki.facade"
