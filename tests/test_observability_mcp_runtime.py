"""Smoke tests for observability MCP HTTP runtimes."""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from apps.mcp_topology.store import ServiceEdge, ServiceRecord, TopologyStore


ROOT = Path(__file__).resolve().parents[1]


def _wait_json(url: str) -> dict[str, object]:
    deadline = time.monotonic() + 10
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                payload = response.read().decode("utf-8")
                data = json.loads(payload)
                assert isinstance(data, dict)
                return data
        except Exception as exc:  # pragma: no cover - diagnostic loop
            last_error = exc
            time.sleep(0.1)
    raise AssertionError(f"{url} did not become ready: {last_error}")


def _post_json(url: str, payload: dict[str, object]) -> dict[str, object]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        data = json.loads(response.read().decode("utf-8"))
        assert isinstance(data, dict)
        return data


def _start(module: str, *, extra_env: dict[str, str] | None = None) -> tuple[subprocess.Popen[str], str]:
    env = os.environ.copy()
    env.update({"PROMETHEUS_URL": "", "LOKI_URL": "", "PYTHONDONTWRITEBYTECODE": "1"})
    if extra_env:
        env.update(extra_env)
    code = """
import importlib, json, sys
from http.server import ThreadingHTTPServer
import apps.observability_http as http

# Authentication is a synthetic Adapter seam; this test does not verify auth.
http.enforce_internal_auth = lambda *args, **kwargs: "diagnosis-identity"

def serve_owned(handler, *, host, port):
    assert (host, port) == ("0.0.0.0", 0)
    with ThreadingHTTPServer((host, port), handler) as server:
        print(json.dumps({"host": host, "port": server.server_port}), flush=True)
        server.serve_forever()

http.serve = serve_owned
sys.argv = [sys.argv[1], "--host", "0.0.0.0", "--port", "0"]
importlib.import_module(sys.argv[0]).main()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", code, module], cwd=ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 10)[0], "runtime startup timed out"
        address = json.loads(process.stdout.readline())
        assert address["host"] == "0.0.0.0" and 0 < address["port"] <= 65535
        url = f"http://127.0.0.1:{address['port']}"
        print(f"owned runtime pid={process.pid} listen=0.0.0.0:{address['port']}")
        return process, url
    except BaseException:
        _stop(process)
        raise


def _stop(process: subprocess.Popen[str]) -> None:
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
    finally:
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()
    assert process.poll() is not None
    print(f"owned runtime pid={process.pid} reaped=true")


def _start_failing_runtime(port: str) -> subprocess.Popen[str]:
    code = """
from apps.observability_http import make_handler
import apps.observability_http as http
from apps.service_http import serve

http.enforce_internal_auth=lambda *args,**kwargs:"diagnosis-identity"

async def fail(_payload):
    raise RuntimeError("boom")

handler = make_handler(
    service_name="mcp-test",
    tool_name="query_metrics",
    query_path="/query_metrics",
    query_handler=fail,
)
serve(handler, host="127.0.0.1", port=%s)
""" % port
    return subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_observability_http_wraps_unexpected_query_exceptions() -> None:
    process = _start_failing_runtime("18086")
    try:
        assert _wait_json("http://127.0.0.1:18086/healthz")["status"] == "ok"
        envelope = _post_json(
            "http://127.0.0.1:18086/query_metrics",
            {"request_id": "runtime-exception-1", "correlation_id": "corr-1"},
        )
        assert envelope["request_id"] == "runtime-exception-1"
        assert envelope["correlation_id"] == "corr-1"
        assert envelope["tool_name"] == "query_metrics"
        assert envelope["status"] == "failed"
        assert envelope["errors"][0]["code"] == "execution_failed"
        assert envelope["errors"][0]["message"] == "boom"
        assert envelope["audit"]["error_code"] == "execution_failed"
    finally:
        _stop(process)


def test_prometheus_mcp_runtime_health_and_query_degradation() -> None:
    process, url = _start("apps.mcp_prometheus.main")
    try:
        health = _wait_json(f"{url}/healthz")
        assert health["service"] == "mcp-prometheus"
        assert health["tool_name"] == "query_metrics"
        assert health["capabilities"] == [{
            "name": "query_metrics", "version": "prometheus-query-v1",
            "read_only": True, "mutation": False, "path": "/query_metrics",
        }]

        envelope = _post_json(
            f"{url}/query_metrics",
            {
                "request_id": "runtime-prom-1",
                "cluster_id": "cluster-a",
                "reason": "runtime smoke",
                "query": "up",
            },
        )
        assert envelope["tool_name"] == "query_metrics"
        assert envelope["status"] == "failed"
        assert envelope["errors"][0]["code"] == "backend_unavailable"
    finally:
        _stop(process)


def test_loki_mcp_runtime_health_and_query_degradation() -> None:
    process, url = _start("apps.mcp_loki.main")
    try:
        health = _wait_json(f"{url}/healthz")
        assert health["service"] == "mcp-loki"
        assert health["tool_name"] == "query_logs"

        envelope = _post_json(
            f"{url}/query_logs",
            {
                "request_id": "runtime-loki-1",
                "cluster_id": "cluster-a",
                "reason": "runtime smoke",
                "query": '{app="payment-api"}',
                "time_range": {"type": "relative", "value": "15m"},
                "max_lines": 20,
            },
        )
        assert envelope["tool_name"] == "query_logs"
        assert envelope["status"] == "failed"
        assert envelope["errors"][0]["code"] == "backend_unavailable"
    finally:
        _stop(process)


def test_topology_mcp_runtime_health_ready_and_query_success(tmp_path: Path) -> None:
    with TopologyStore(tmp_path / "topology.db") as store:
        store.upsert_service(ServiceRecord("cluster-a", "payments", "payment-api", workload_kind="Deployment"))
        store.upsert_service(ServiceRecord("cluster-a", "payments", "billing-api", workload_kind="Deployment"))
        store.add_edge(
            ServiceEdge(
                "cluster-a",
                "payments",
                "payment-api",
                "cluster-a",
                "payments",
                "billing-api",
                "depends_on",
                "manual",
                0.9,
            )
        )

    process, url = _start("apps.mcp_topology.main", extra_env={"AIOPS_TOPOLOGY_DB_PATH": str(tmp_path / "topology.db")})
    try:
        health = _wait_json(f"{url}/healthz")
        assert health["service"] == "mcp-topology"
        assert health["tool_name"] == "get_service_topology"
        assert health["query_path"] == "/get_service_topology"

        ready = _wait_json(f"{url}/readyz")
        assert ready["status"] == "ok"
        assert ready["tool_name"] == "get_service_topology"

        envelope = _post_json(
            f"{url}/get_service_topology",
            {
                "request_id": "runtime-topology-1",
                "correlation_id": "corr-topology-1",
                "cluster_id": "cluster-a",
                "namespace": "payments",
                "service": "payment-api",
            },
        )
        assert envelope["request_id"] == "runtime-topology-1"
        assert envelope["correlation_id"] == "corr-topology-1"
        assert envelope["tool_name"] == "get_service_topology"
        assert envelope["status"] == "succeeded"
        assert envelope["data"]["service"]["found"] is True
        assert envelope["data"]["edges"]["outgoing"][0]["to"]["service"] == "billing-api"
        assert envelope["evidence_refs"][0]["source"] == "topology"
        assert envelope["evidence_refs"][0]["ref_id"] == "ev_topology_cluster-a_payments_payment-api"
        assert envelope["audit"]["status"] == "succeeded"
    finally:
        _stop(process)


def test_topology_mcp_runtime_returns_structured_missing_reason(tmp_path: Path) -> None:
    process, url = _start("apps.mcp_topology.main", extra_env={"AIOPS_TOPOLOGY_DB_PATH": str(tmp_path / "topology.db")})
    try:
        assert _wait_json(f"{url}/healthz")["status"] == "ok"

        envelope = _post_json(
            f"{url}/get_service_topology",
            {
                "request_id": "runtime-topology-missing",
                "cluster_id": "cluster-a",
                "namespace": "payments",
                "service": "missing-api",
            },
        )
        assert envelope["tool_name"] == "get_service_topology"
        assert envelope["status"] == "partial"
        assert envelope["data"]["service"]["found"] is False
        assert envelope["evidence_refs"] == []
        assert "service_not_found" in envelope["data"]["warnings"]
        assert envelope["errors"][0]["code"] == "service_not_found"
        assert envelope["errors"][0]["details"]["warnings"] == ["service_not_found"]
        assert envelope["audit"]["error_code"] == "service_not_found"
    finally:
        _stop(process)
