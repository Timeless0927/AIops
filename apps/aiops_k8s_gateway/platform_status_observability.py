"""Native observability availability Adapter for Platform Status."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from urllib import parse, request

from apps.observability_runtime import configuration, load_tls
from apps.service_http import read_bounded_body


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_status(
    _request_id: str,
    *,
    clock: Callable[[], float] = time.time,
    timeout_seconds: float = 2.5,
) -> dict[str, object]:
    prometheus_url = os.getenv("PROMETHEUS_URL", "").strip()
    loki_url = os.getenv("LOKI_URL", "").strip()
    configured = bool(prometheus_url and loki_url)
    if not configured:
        return {
            "configuration": "absent",
            "prometheus": {"state": "unavailable", "observed_at": None},
            "loki": {"state": "unavailable", "observed_at": None},
        }

    executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="observability-status")
    futures = {
        "prometheus": executor.submit(
            _prometheus_available, prometheus_url, timeout_seconds,
        ),
        "loki": executor.submit(_loki_available, loki_url, timeout_seconds),
    }
    completed, _ = wait(futures.values(), timeout=timeout_seconds)
    observed_at = clock()
    result: dict[str, object] = {"configuration": "present"}
    for name, future in futures.items():
        available = False
        if future in completed:
            try:
                available = bool(future.result())
            except Exception:
                pass
        result[name] = {
            "state": "available" if available else "unavailable",
            "observed_at": observed_at,
        }
    executor.shutdown(wait=False, cancel_futures=True)
    return result


def _prometheus_available(base_url: str, timeout_seconds: float) -> bool:
    query = parse.urlencode({"query": "up"})
    payload = _read(f"{base_url.rstrip('/')}/api/v1/query?{query}", timeout_seconds)
    value = json.loads(payload.decode() or "{}")
    return isinstance(value, dict) and value.get("status") == "success"


def _loki_available(base_url: str, timeout_seconds: float) -> bool:
    _read(f"{base_url.rstrip('/')}/ready", timeout_seconds)
    return True


def _read(url: str, timeout_seconds: float) -> bytes:
    outbound = request.Request(url, headers={"Accept": "application/json"})
    open_request = request.urlopen
    parsed = parse.urlsplit(url)
    if parsed.scheme == 'https':
        config = configuration(os.environ)
        origin = parsed.scheme + '://' + parsed.netloc
        if (config is None or type(config['version']) is not int or config['version'] != 1
                or config['kind'] != 'gateway'
                or not any(r['origin'] == origin for r in config['record_profiles'])):
            raise ValueError('backend_tls_configuration_unavailable')
        tls = config['listener']['tls']
        if any(tls[k] is None for k in ('cert_file', 'key_file')):
            raise ValueError('backend_client_identity_required')
        opener = request.build_opener(request.ProxyHandler({}), _NoRedirect(),
                                      request.HTTPSHandler(context=load_tls(tls)))
        open_request = opener.open
    with open_request(outbound, timeout=timeout_seconds) as response:
        return read_bounded_body(response)
