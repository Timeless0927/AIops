"""Split service packaging guardrails."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
import yaml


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


def _start(module: str, *args: str, env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    process_env = os.environ.copy()
    if env:
        process_env.update(env)
    return subprocess.Popen(
        [sys.executable, "-m", module, *args],
        cwd=ROOT,
        env=process_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_dockerfile_declares_independent_service_targets() -> None:
    dockerfile = Path("Dockerfile.aiops").read_text(encoding="utf-8")

    assert "FROM base AS gateway" in dockerfile
    assert "FROM python:3.11-slim AS verification" in dockerfile
    assert "FROM base AS diagnosis" in dockerfile
    assert "FROM base AS notification" in dockerfile
    assert "FROM base AS connectors" in dockerfile
    assert "FROM base AS mcp-prometheus" in dockerfile
    assert "FROM base AS mcp-loki" in dockerfile
    assert "FROM base AS mcp-topology" in dockerfile
    assert "FROM base AS diagnosis-smoke" in dockerfile
    assert "FROM base AS aiops" not in dockerfile
    assert "pip install --retries 5 --timeout 120 -r /app/requirements-runtime.txt" in dockerfile
    assert "diagnosis-agent" not in dockerfile
    assert "console-web" not in dockerfile
    assert "node:22-alpine" not in dockerfile
    assert "nginx:1.27-alpine" not in dockerfile
    assert "aiops_console_web" not in dockerfile
    assert 'ENTRYPOINT ["/app/deploy/entrypoint-gateway.sh"]' in dockerfile
    assert 'ENTRYPOINT ["python3", "-m", "verification_service"]' in dockerfile
    assert 'ENTRYPOINT ["/app/deploy/entrypoint-diagnosis.sh"]' in dockerfile
    assert 'ENTRYPOINT ["/app/deploy/entrypoint-notification.sh"]' in dockerfile
    assert 'ENTRYPOINT ["/app/deploy/entrypoint-connector.sh"]' in dockerfile
    assert 'ENTRYPOINT ["/app/deploy/entrypoint-mcp-prometheus.sh"]' in dockerfile
    assert 'ENTRYPOINT ["/app/deploy/entrypoint-mcp-loki.sh"]' in dockerfile
    assert 'ENTRYPOINT ["/app/deploy/entrypoint-mcp-topology.sh"]' in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert dockerfile.count("apps/internal_auth.py") == 7


def test_diagnosis_smoke_copies_the_production_toolsets_boundary() -> None:
    dockerfile = Path("Dockerfile.aiops").read_text(encoding="utf-8")
    diagnosis_smoke = dockerfile.split("FROM base AS diagnosis-smoke", 1)[1]

    assert "COPY toolsets /app/toolsets" in diagnosis_smoke


def test_gateway_image_defaults_include_alertmanager_handoff_env() -> None:
    dockerfile = Path("Dockerfile.aiops").read_text(encoding="utf-8")

    assert "AIOPS_CONNECTOR_URL=http://connector:8081" in dockerfile
    assert "AIOPS_DIAGNOSIS_URL=http://diagnosis:8082" in dockerfile
    assert "AIOPS_DIAGNOSIS_PATH=/diagnosis/sessions" in dockerfile


def test_dockerfile_does_not_copy_entire_repository_into_service_images() -> None:
    dockerfile = Path("Dockerfile.aiops").read_text(encoding="utf-8")

    for line in dockerfile.splitlines():
        if line.startswith("COPY "):
            for source in shlex.split(line)[1:-1]:
                assert (ROOT / source).exists(), f"Docker COPY source missing: {source}"

    assert "COPY . /app" not in dockerfile
    assert "COPY requirements-runtime.txt /app/requirements-runtime.txt" in dockerfile
    assert "COPY tests " not in dockerfile
    assert "COPY docs " not in dockerfile
    assert "COPY .git " not in dockerfile

    service_copy_boundaries = {
        "gateway": (
            "COPY apps/aiops_k8s_gateway /app/apps/aiops_k8s_gateway",
            "COPY deploy/entrypoint-gateway.sh /app/deploy/entrypoint-gateway.sh",
        ),
        "connectors": (
            "COPY apps/cluster_connector /app/apps/cluster_connector",
            "COPY toolsets/__init__.py toolsets/k8s_redact.py /app/toolsets/",
            "COPY deploy/entrypoint-connector.sh /app/deploy/entrypoint-connector.sh",
        ),
        "mcp-prometheus": (
            "COPY apps/mcp_prometheus /app/apps/mcp_prometheus",
            "COPY toolsets/__init__.py toolsets/audit_log.py /app/toolsets/",
            "COPY deploy/entrypoint-mcp-prometheus.sh /app/deploy/entrypoint-mcp-prometheus.sh",
        ),
        "mcp-loki": (
            "COPY apps/mcp_loki /app/apps/mcp_loki",
            "COPY toolsets/__init__.py toolsets/audit_log.py /app/toolsets/",
            "COPY deploy/entrypoint-mcp-loki.sh /app/deploy/entrypoint-mcp-loki.sh",
        ),
        "mcp-topology": (
            "COPY apps/mcp_topology /app/apps/mcp_topology",
            "COPY toolsets/__init__.py /app/toolsets/",
            "COPY deploy/entrypoint-mcp-topology.sh /app/deploy/entrypoint-mcp-topology.sh",
        ),
        "notification": (
            "COPY notification_service /app/notification_service",
            "COPY runtime/__init__.py runtime/service_image_smoke.py /app/runtime/",
            "COPY deploy/entrypoint-notification.sh /app/deploy/entrypoint-notification.sh",
        ),
        "diagnosis": (
            "COPY diagnosis_service /app/diagnosis_service",
            "COPY toolsets /app/toolsets",
            "COPY deploy/entrypoint-diagnosis.sh /app/deploy/entrypoint-diagnosis.sh",
        ),
        "verification": (
            "COPY verification_service /app/verification_service",
            "COPY runtime/__init__.py runtime/service_image_smoke.py /app/runtime/",
        ),
    }
    for expected_lines in service_copy_boundaries.values():
        for expected_line in expected_lines:
            assert expected_line in dockerfile
    assert "COPY apps/aiops_console" not in dockerfile


def test_dockerignore_excludes_non_runtime_build_context() -> None:
    dockerignore = Path(".dockerignore").read_text(encoding="utf-8").splitlines()

    for ignored in (
        ".git",
        ".github",
        ".agents",
        ".pytest_cache",
        "__pycache__",
        "**/__pycache__",
        "*.pyc",
        "tests",
        "docs",
        "deploy/k8s",
        "docker-compose.services.yml",
    ):
        assert ignored in dockerignore


def test_k8s_readme_documents_dockerfile_targets_and_copy_boundaries() -> None:
    readme = Path("deploy/k8s/README.md").read_text(encoding="utf-8")

    assert "Dockerfile path `Dockerfile.aiops`" in readme
    for target in (
        "`gateway`",
        "`verification`",
        "`connectors`",
        "`diagnosis`",
        "`mcp-prometheus`",
        "`mcp-loki`",
        "`mcp-topology`",
    ):
        assert target in readme
    assert "aiops-console-web" not in readme
    assert "console-web" not in readme
    assert "The Dockerfile must not use `COPY . /app`" in readme
    assert "tests/`, `docs/`, `deploy/k8s/`" in readme


def test_k8s_config_wires_gateway_to_diagnosis_handoff() -> None:
    configmap = yaml.safe_load(Path("deploy/k8s/base/configmap.yaml").read_text(encoding="utf-8"))
    data = configmap["data"]
    assert data["AIOPS_DIAGNOSIS_URL"] == "http://aiops-diagnosis:8082"
    assert data["AIOPS_DIAGNOSIS_PATH"] == "/diagnosis/sessions"
    assert data["AIOPS_TOPOLOGY_MCP_URL"] == "http://aiops-mcp-topology:8085"


def test_compose_smoke_wires_gateway_diagnosis_and_connectors() -> None:
    compose = yaml.safe_load(Path("docker-compose.services.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    assert services["gateway"]["build"]["target"] == "gateway"
    assert services["connector"]["build"]["target"] == "connectors"
    assert services["diagnosis"]["build"]["target"] == "diagnosis-smoke"
    assert services["smoke"]["build"]["target"] == "diagnosis-smoke"
    assert services["smoke"]["command"] == ["python3", "-m", "runtime.service_mesh_smoke"]
    assert services["gateway"]["environment"]["AIOPS_CONNECTOR_URL"] == "http://connector:8081"
    assert services["gateway"]["environment"]["AIOPS_DIAGNOSIS_URL"] == "http://diagnosis:8082"
    assert services["diagnosis"]["environment"]["AIOPS_GATEWAY_URL"] == "http://gateway:8080"
    assert services["diagnosis"]["environment"]["AIOPS_DATA_DIR"] == "/tmp"
    assert all(
        "AIOPS_GATEWAY_WRITEBACK_SECRET" not in service.get("environment", {})
        and "AIOPS_GATEWAY_SERVICE_TOKEN" not in service.get("environment", {})
        for service in services.values()
    )


def test_ci_matrix_builds_observability_mcp_targets() -> None:
    workflow = yaml.safe_load(Path(".github/workflows/docker-image.yml").read_text(encoding="utf-8"))
    services = workflow["jobs"]["build-service-images"]["strategy"]["matrix"]["service"]
    by_name = {service["name"]: service for service in services}

    assert by_name["mcp-prometheus"]["target"] == "mcp-prometheus"
    assert by_name["mcp-prometheus"]["image"] == "timelessmao/aiops-mcp-prometheus"
    assert by_name["mcp-prometheus"]["tag-prefix"] == ""
    assert by_name["mcp-loki"]["target"] == "mcp-loki"
    assert by_name["mcp-loki"]["image"] == "timelessmao/aiops-mcp-loki"
    assert by_name["mcp-loki"]["tag-prefix"] == ""
    assert by_name["mcp-topology"]["target"] == "mcp-topology"
    assert by_name["mcp-topology"]["image"] == "timelessmao/aiops-mcp-topology"
    assert by_name["mcp-topology"]["tag-prefix"] == ""
    assert "console-web" not in by_name
    assert all(service["image"] != "timelessmao/hub" for service in services)

    smoke_step = next(
        step
        for step in workflow["jobs"]["build-service-images"]["steps"]
        if step.get("name") == "Run split service import smoke"
    )
    assert 'SERVICE_NAME="${{ matrix.service.name }}"' in smoke_step["run"]
    assert "-m runtime.service_image_smoke" in smoke_step["run"]
    assert "if" not in smoke_step
    assert all(step.get("name") != "Run console web smoke" for step in workflow["jobs"]["build-service-images"]["steps"])


def test_split_service_entrypoints_forward_explicit_commands() -> None:
    for script in (
        "deploy/entrypoint-gateway.sh",
        "deploy/entrypoint-diagnosis.sh",
        "deploy/entrypoint-connector.sh",
        "deploy/entrypoint-mcp-prometheus.sh",
        "deploy/entrypoint-mcp-loki.sh",
        "deploy/entrypoint-mcp-topology.sh",
    ):
        result = subprocess.run(
            ["bash", script, "python3", "-c", "print('ok')"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert result.stdout.strip() == "ok"


def test_gateway_entrypoint_sets_alertmanager_handoff_defaults(tmp_path: Path) -> None:
    wrapper_dir = tmp_path / "bin"
    wrapper_dir.mkdir()
    log_path = tmp_path / "env.log"

    script = wrapper_dir / "python3"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s\\n' \"$AIOPS_CONNECTOR_URL\" \"$AIOPS_DIAGNOSIS_URL\" \"$AIOPS_DIAGNOSIS_PATH\" > {log_path}\n",
        encoding="utf-8",
    )
    script.chmod(0o755)

    env = os.environ.copy()
    for name in ("AIOPS_CONNECTOR_URL", "AIOPS_DIAGNOSIS_URL", "AIOPS_DIAGNOSIS_PATH"):
        env.pop(name, None)
    env["PATH"] = f"{wrapper_dir}:{env['PATH']}"

    subprocess.run(
        ["bash", "deploy/entrypoint-gateway.sh"],
        cwd=ROOT,
        env=env,
        check=True,
        timeout=5,
    )

    assert log_path.read_text(encoding="utf-8").splitlines() == [
        "http://connector:8081",
        "http://diagnosis:8082",
        "/diagnosis/sessions",
    ]


def test_gateway_and_connector_smoke_connectivity(tmp_path: Path) -> None:
    gateway = _start(
        "apps.aiops_k8s_gateway.main",
        "--host",
        "127.0.0.1",
        "--port",
        "18080",
        env={
            "AIOPS_CONNECTOR_URL": "http://127.0.0.1:18081",
            "AIOPS_DATA_DIR": str(tmp_path / "gateway"),
        },
    )
    connector = _start(
        "apps.cluster_connector.main",
        "--host",
        "127.0.0.1",
        "--port",
        "18081",
        env={
            "AIOPS_GATEWAY_URL": "http://127.0.0.1:18080",
            "AIOPS_DATA_DIR": str(tmp_path / "connector"),
            "AIOPS_CONNECTOR_ID": "connector-test",
            "AIOPS_CLUSTER_ID": "cluster-test",
            "AIOPS_NAMESPACE_SCOPE": "default,kube-system",
        },
    )
    try:
        assert _wait_json("http://127.0.0.1:18080/healthz")["status"] == "ok"
        connector_health = _wait_json("http://127.0.0.1:18081/healthz")
        assert connector_health["status"] == "ok"
        assert connector_health["registration"]["cluster_id"] == "cluster-test"
        assert _wait_json("http://127.0.0.1:18080/connectivity/connector")["status"] == "ok"
    finally:
        for process in (connector, gateway):
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


def test_diagnosis_smoke_connectivity_to_gateway(tmp_path: Path) -> None:
    gateway = _start(
        "apps.aiops_k8s_gateway.main",
        "--host",
        "127.0.0.1",
        "--port",
        "18082",
        env={"AIOPS_DATA_DIR": str(tmp_path / "gateway")},
    )
    diagnosis = _start(
        "diagnosis_service.service_main",
        "--host",
        "127.0.0.1",
        "--port",
        "18083",
        env={
            "AIOPS_GATEWAY_URL": "http://127.0.0.1:18082",
            "AIOPS_DATA_DIR": str(tmp_path / "diagnosis"),
        },
    )
    try:
        assert _wait_json("http://127.0.0.1:18082/healthz")["status"] == "ok"
        assert _wait_json("http://127.0.0.1:18083/healthz")["status"] == "ok"
        assert _wait_json("http://127.0.0.1:18083/connectivity/gateway")["status"] == "ok"
    finally:
        for process in (diagnosis, gateway):
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
