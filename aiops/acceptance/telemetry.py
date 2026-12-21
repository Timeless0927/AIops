"""Real Cluster telemetry probe for A01 S06."""

from __future__ import annotations

import hashlib
import json
import shlex
import time
import urllib.parse
from typing import Any

from .command import CommandExecutor
from .run_one_decisions import valid_run_id


def _labels_sha256(value: object) -> str:
    labels = value if isinstance(value, dict) else {}
    return hashlib.sha256(
        json.dumps(labels, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class KubernetesTelemetryProbe:
    def __init__(self, commands: CommandExecutor, *, now=time.time) -> None:
        self.commands = commands
        self.now = now

    def probe(self) -> dict[str, Any]:
        self._commands: list[dict[str, Any]] = []
        targets_payload = self._get_json(
            "http://aiops-prometheus:9090/api/v1/targets",
            deployment="aiops-mcp-prometheus",
        )
        health_by_job: dict[str, list[str]] = {}
        for item in targets_payload.get("data", {}).get("activeTargets", []):
            job = str(item.get("labels", {}).get("job"))
            health_by_job.setdefault(job, []).append(str(item.get("health")))
        targets = {
            job: "up" if health and all(item == "up" for item in health) else "down"
            for job, health in health_by_job.items()
        }
        rules_payload = self._get_json(
            "http://aiops-prometheus:9090/api/v1/rules",
            deployment="aiops-mcp-prometheus",
        )
        rules = [
            rule
            for group in rules_payload.get("data", {}).get("groups", [])
            for rule in group.get("rules", [])
        ]
        query = urllib.parse.urlencode(
            {"query": '{__name__=~"aiops_.+",namespace="aiops-system"}'}
        )
        series_payload = self._get_json(
            f"http://aiops-prometheus:9090/api/v1/query?{query}",
            deployment="aiops-mcp-prometheus",
        )
        series = series_payload.get("data", {}).get("result", [])
        end = int(self.now() * 1_000_000_000)
        loki_query = urllib.parse.urlencode(
            {
                "query": '{namespace="aiops-system"}',
                "start": end - 15 * 60 * 1_000_000_000,
                "end": end,
                "limit": 20,
            }
        )
        loki_payload = self._get_json(
            f"http://aiops-loki:3100/loki/api/v1/query_range?{loki_query}",
            deployment="aiops-mcp-loki",
        )
        streams = loki_payload.get("data", {}).get("result", [])
        alertmanager = self._exec_json(
            "amtool --alertmanager.url=http://127.0.0.1:9093 --output=json config show",
            deployment="aiops-alertmanager",
        )
        original_config = str(alertmanager.get("config", {}).get("original", ""))
        mcp_prometheus = self._mcp(
            "aiops-mcp-prometheus:8083",
            "/query_metrics",
            {
                "request_id": "acceptance-s06-prometheus",
                "cluster_id": "pilot-cluster",
                "namespace": "aiops-system",
                "service": "aiops-gateway",
                "reason": "A01 real guarded Prometheus query",
                "query": 'aiops_gateway_sse_connections{namespace="aiops-system"}',
                "max_series": 5,
                "step": "15s",
            },
        )
        mcp_loki = self._mcp(
            "aiops-mcp-loki:8084",
            "/query_logs",
            {
                "request_id": "acceptance-s06-loki",
                "cluster_id": "pilot-cluster",
                "namespace": "aiops-system",
                "service": "aiops-gateway",
                "reason": "A01 real guarded Loki query",
                "query": '{namespace="aiops-system", app="aiops-gateway"}',
                "time_range": {"type": "relative", "value": "15m"},
                "max_lines": 20,
                "sample_size": 5,
            },
        )
        return {
            "targets": dict(sorted(targets.items())),
            "rules_loaded": bool(rules) and all(rule.get("health") == "ok" for rule in rules),
            "rule_names_sha256": hashlib.sha256(
                "\n".join(sorted(str(rule.get("name")) for rule in rules)).encode()
            ).hexdigest(),
            "workload_series": len(series),
            "series_label_hashes": [
                hashlib.sha256(json.dumps(item.get("metric", {}), sort_keys=True).encode()).hexdigest()
                for item in series
            ],
            "loki_streams": len(streams),
            "loki_stream_label_hashes": [
                hashlib.sha256(json.dumps(item.get("stream", {}), sort_keys=True).encode()).hexdigest()
                for item in streams
            ],
            "alertmanager_route": (
                "receiver: gateway" in original_config
                and 'aiops_route="gateway"' in original_config
            ),
            "mcp_prometheus": self._safe_mcp(mcp_prometheus, "returned_series"),
            "mcp_loki": self._safe_mcp(mcp_loki, "returned_lines"),
            "commands": self._commands,
        }

    def probe_v02(self, run_id: str) -> dict[str, Any]:
        if not valid_run_id(run_id):
            raise ValueError("controlled run ID is invalid")
        self._commands = []
        selectors = {
            "namespace": "aiops-verification",
            "deployment": "verification-api",
            "run_id": run_id,
        }
        fault_query = urllib.parse.urlencode({
            "query": (
                'aiops_verification_fault_active{namespace="aiops-verification",'
                f'service="verification-api",run_id="{run_id}"}} == 1'
            ),
        })
        unavailable_query = urllib.parse.urlencode({
            "query": (
                'kube_deployment_status_replicas_unavailable{namespace="aiops-verification",'
                'deployment="verification-api"} >= 1'
            ),
        })
        fault = self._get_json(
            f"http://aiops-prometheus:9090/api/v1/query?{fault_query}",
            deployment="aiops-mcp-prometheus",
        )
        unavailable = self._get_json(
            f"http://aiops-prometheus:9090/api/v1/query?{unavailable_query}",
            deployment="aiops-mcp-prometheus",
        )
        prometheus = self._get_json(
            "http://aiops-prometheus:9090/api/v1/alerts",
            deployment="aiops-mcp-prometheus",
        )
        end = int(self.now() * 1_000_000_000)
        log_query = urllib.parse.urlencode({
            "query": (
                '{namespace="aiops-verification",container="verification-api"} '
                f'|= "{run_id}" |= "verification_fault_activated"'
            ),
            "start": end - 30 * 60 * 1_000_000_000,
            "end": end,
            "limit": 20,
        })
        loki = self._get_json(
            f"http://aiops-loki:3100/loki/api/v1/query_range?{log_query}",
            deployment="aiops-mcp-loki",
        )
        alertmanager = self._exec_json_value(
            "amtool --alertmanager.url=http://127.0.0.1:9093 --output=json alert query",
            deployment="aiops-alertmanager",
        )
        if not isinstance(alertmanager, list):
            raise RuntimeError("Alertmanager alert query returned a non-list")
        prometheus_items = [
            item for item in prometheus.get("data", {}).get("alerts", [])
            if item.get("state") == "firing"
            and all(item.get("labels", {}).get(key) == value for key, value in selectors.items())
            and item.get("labels", {}).get("alertname") == "AIOpsVerificationWorkloadUnavailable"
        ]
        alertmanager_items = [
            item for item in alertmanager
            if item.get("status", {}).get("state") == "active"
            and all(item.get("labels", {}).get(key) == value for key, value in selectors.items())
            and item.get("labels", {}).get("alertname") == "AIOpsVerificationWorkloadUnavailable"
            and item.get("fingerprint")
        ]
        prometheus_label_hashes = {
            _labels_sha256(item.get("labels")) for item in prometheus_items
        }
        matched_alertmanager = sorted({
            (str(item["fingerprint"]), _labels_sha256(item.get("labels")))
            for item in alertmanager_items
            if _labels_sha256(item.get("labels")) in prometheus_label_hashes
        })
        streams = loki.get("data", {}).get("result", [])
        line_refs = [
            hashlib.sha256(f"{timestamp}\n{line}".encode()).hexdigest()
            for stream in streams
            for timestamp, line in stream.get("values", [])
        ]
        return {
            "run_id": run_id,
            "observed_at": self.now(),
            "fault_metric_series": len(fault.get("data", {}).get("result", [])),
            "deployment_unavailable_series": len(
                unavailable.get("data", {}).get("result", [])
            ),
            "activation_log_lines": len(line_refs),
            "activation_log_ref_hashes": line_refs,
            "prometheus_alerts": [
                {"labels_sha256": labels_sha256, "state": "firing"}
                for labels_sha256 in sorted(prometheus_label_hashes)
            ],
            "alertmanager_alerts": [
                {
                    "fingerprint": fingerprint,
                    "labels_sha256": labels_sha256,
                    "status": "active",
                }
                for fingerprint, labels_sha256 in matched_alertmanager
            ],
            "commands": self._commands,
        }

    def probe_v06(self, run_id: str, alert_fingerprint: str) -> dict[str, Any]:
        if not run_id or not alert_fingerprint:
            raise ValueError("controlled run and alert fingerprint must be non-empty")
        self._commands = []
        selectors = {
            "namespace": "aiops-verification",
            "deployment": "verification-api",
            "service": "verification-api",
            "run_id": run_id,
        }
        recovery_query = urllib.parse.urlencode({
            "query": (
                'aiops_verification_fault_active{namespace="aiops-verification",'
                f'service="verification-api",run_id="{run_id}"}} == 0'
            ),
        })
        recovery = self._get_json(
            f"http://aiops-prometheus:9090/api/v1/query?{recovery_query}",
            deployment="aiops-mcp-prometheus",
        )
        prometheus = self._get_json(
            "http://aiops-prometheus:9090/api/v1/alerts",
            deployment="aiops-mcp-prometheus",
        )
        end = int(self.now() * 1_000_000_000)
        log_query = urllib.parse.urlencode({
            "query": (
                '{namespace="aiops-verification",container="verification-api"} '
                f'|= "{run_id}" |= "verification_fault_recovered"'
            ),
            "start": end - 30 * 60 * 1_000_000_000,
            "end": end,
            "limit": 20,
        })
        loki = self._get_json(
            f"http://aiops-loki:3100/loki/api/v1/query_range?{log_query}",
            deployment="aiops-mcp-loki",
        )
        alertmanager = self._exec_json_value(
            "amtool --alertmanager.url=http://127.0.0.1:9093 --output=json alert query",
            deployment="aiops-alertmanager",
        )
        if not isinstance(alertmanager, list):
            raise RuntimeError("Alertmanager alert query returned a non-list")
        prometheus_firing = any(
            item.get("state") == "firing"
            and all(item.get("labels", {}).get(key) == value for key, value in selectors.items())
            and item.get("labels", {}).get("alertname") == "AIOpsVerificationWorkloadUnavailable"
            for item in prometheus.get("data", {}).get("alerts", [])
        )
        alertmanager_active = any(
            item.get("fingerprint") == alert_fingerprint
            and item.get("status", {}).get("state") == "active"
            for item in alertmanager
        )
        streams = loki.get("data", {}).get("result", [])
        recovery_series = recovery.get("data", {}).get("result", [])
        metric_times = [
            float(item["value"][0])
            for item in recovery_series
            if isinstance(item, dict)
            and isinstance(item.get("value"), list)
            and len(item["value"]) == 2
        ]
        metric_zero = bool(recovery_series) and all(
            isinstance(item, dict)
            and all(item.get("metric", {}).get(key) == value for key, value in selectors.items())
            and isinstance(item.get("value"), list)
            and len(item["value"]) == 2
            and float(item["value"][1]) == 0
            for item in recovery_series
        ) and len(metric_times) == len(recovery_series)
        log_entries = [
            (int(timestamp) / 1_000_000_000, str(timestamp), line)
            for stream in streams
            if stream.get("stream", {}).get("namespace") == "aiops-verification"
            and stream.get("stream", {}).get("container") == "verification-api"
            for timestamp, line in stream.get("values", [])
        ]
        line_refs = [
            hashlib.sha256(f"{timestamp}\n{line}".encode()).hexdigest()
            for _observed_at, timestamp, line in log_entries
        ]
        return {
            "run_id": run_id,
            "alert_fingerprint": alert_fingerprint,
            "observed_at": self.now(),
            "recovery_metric_series": len(recovery_series),
            "recovery_metric_zero": metric_zero,
            "recovery_metric_observed_at": min(metric_times) if metric_times else None,
            "recovery_log_lines": len(line_refs),
            "recovery_log_ref_hashes": line_refs,
            "recovery_log_observed_at": min(
                (observed_at for observed_at, _timestamp, _line in log_entries),
                default=None,
            ),
            "prometheus_alert_firing": prometheus_firing,
            "alertmanager_alert_active": alertmanager_active,
            "commands": self._commands,
        }

    def _get_json(self, url: str, *, deployment: str) -> dict[str, Any]:
        script = f"curl --noproxy '*' -fsS {shlex.quote(url)}"
        return self._exec_json(script, deployment=deployment)

    def _mcp(self, service: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, separators=(",", ":"))
        script = (
            "token=$(cat /var/run/secrets/aiops-internal/token); "
            "curl --noproxy '*' -fsS -H \"Authorization: Bearer $token\" "
            "-H 'Content-Type: application/json' "
            f"-d {shlex.quote(body)} http://{service}{path}"
        )
        return self._exec_json(script, deployment="aiops-gateway")

    def _exec_json(self, script: str, *, deployment: str) -> dict[str, Any]:
        payload = self._exec_json_value(script, deployment=deployment)
        if not isinstance(payload, dict):
            raise RuntimeError("in-Cluster telemetry query returned a non-object")
        return payload

    def _exec_json_value(self, script: str, *, deployment: str) -> Any:
        result = self.commands.run(
            [
                "kubectl", "-n", "aiops-system", "exec", f"deployment/{deployment}",
                "--", "sh", "-ec", script,
            ],
            timeout=60,
        )
        self._commands.append(
            {
                "command": list(result.command[:-1]) + [
                    "script-sha256:" + hashlib.sha256(script.encode()).hexdigest()
                ],
                "exit_code": result.exit_code,
                "started_at": result.started_at,
                "completed_at": result.completed_at,
                "duration_seconds": result.duration_seconds,
            }
        )
        if result.exit_code != 0:
            raise RuntimeError("in-Cluster telemetry query failed")
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("in-Cluster telemetry query returned invalid JSON") from exc
        return payload

    @staticmethod
    def _safe_mcp(payload: dict[str, Any], count_key: str) -> dict[str, Any]:
        data = payload.get("data", {})
        return {
            "status": payload.get("status"),
            count_key: data.get(count_key, 0),
            "evidence_ref_hashes": [
                hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
                for item in payload.get("evidence_refs", [])
            ],
        }
