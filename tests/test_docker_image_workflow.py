"""Docker image workflow guardrails."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "docker-image.yml"


def test_only_main_push_publishes_and_drafts_skip_image_builds() -> None:
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert workflow["on"] == {
        "push": {"branches": ["main"]},
        "pull_request": {"types": ["opened", "synchronize", "reopened", "ready_for_review"]},
    }
    build = workflow["jobs"]["build-service-images"]
    assert build["if"] == "github.event_name != 'pull_request' || github.event.pull_request.draft == false"
    assert build["permissions"] == {"contents": "read"}
    for step in build["steps"]:
        if step.get("uses", "").startswith("docker/login-action") or step.get("with", {}).get("push") == "true":
            assert step["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/main'"


def test_image_smoke_runs_before_registry_login() -> None:
    """Local image smoke must leave evidence even when registry credentials fail."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["build-service-images"]["steps"]
    step_names = [step["name"] for step in steps]

    smoke_build = step_names.index("Build local service image for smoke")
    smoke_run = step_names.index("Run split service import smoke")
    registry_login = step_names.index("Log in to Aliyun Container Registry")
    publish_build = step_names.index("Build and push service image")

    assert smoke_build < smoke_run < registry_login < publish_build


def test_split_service_targets_publish_digests() -> None:
    """CI must build and publish each independently deployable service target."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["build-service-images"]
    services = {
        item["name"]: item
        for item in job["strategy"]["matrix"]["service"]
    }

    assert services["gateway"]["target"] == "gateway"
    assert services["verification"]["target"] == "verification"
    assert set(services) == {
        "gateway", "verification", "notification", "connectors",
        "mcp-prometheus", "mcp-loki", "mcp-topology",
    }
    assert services["connectors"]["target"] == "connectors"
    assert services["gateway"]["image"] == "timelessmao/aiops-gateway"
    assert services["verification"]["image"] == "timelessmao/aiops-verification"
    assert services["notification"]["target"] == "notification"
    assert services["notification"]["image"] == "timelessmao/aiops-notification"
    assert services["connectors"]["image"] == "timelessmao/aiops-connectors"
    assert services["mcp-prometheus"]["image"] == "timelessmao/aiops-mcp-prometheus"
    assert services["mcp-loki"]["image"] == "timelessmao/aiops-mcp-loki"
    assert services["mcp-topology"]["target"] == "mcp-topology"
    assert services["mcp-topology"]["image"] == "timelessmao/aiops-mcp-topology"
    assert all(service["image"] != "timelessmao/hub" for service in services.values())
    assert services["gateway"]["tag-prefix"] == ""
    assert services["connectors"]["tag-prefix"] == ""

    metadata_step = next(step for step in job["steps"] if step["name"] == "Extract image metadata")
    tag_config = metadata_step["with"]["tags"]
    assert "value=latest" in tag_config
    assert "candidate-" not in tag_config
    assert "prefix=${{ matrix.service.tag-prefix }}" in tag_config

    summary_step = next(step for step in job["steps"] if step["name"] == "Summarize published service image")
    assert summary_step["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"

    identity_step = next(step for step in job["steps"] if step["name"] == "Write published image identity")
    assert identity_step["env"]["SOURCE_SHA"] == "${{ github.sha }}"
    assert '"source_sha"' in identity_step["run"]
    artifact_step = next(step for step in job["steps"] if step["name"] == "Upload published image identity")
    assert artifact_step["uses"] == "actions/upload-artifact@v4"
    assert artifact_step["with"]["name"] == "published-image-${{ matrix.service.name }}"
    assert artifact_step["with"]["if-no-files-found"] == "error"


def test_compose_smoke_job_runs_after_service_builds() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["smoke-service-compose"]

    assert job["needs"] == "build-service-images"
    command = "\n".join(
        step.get("run", "") for step in job["steps"] if step["name"] == "Run split service compose smoke"
    )
    assert "docker compose -f docker-compose.services.yml up" in command
    assert "--attach-dependencies" in command
    assert "--exit-code-from smoke" in command


def test_split_service_assets_keep_compose_smoke_runnable() -> None:
    dockerfile = (ROOT / "Dockerfile.aiops").read_text(encoding="utf-8")
    targets = set(re.findall(r"^FROM .+ AS (\S+)$", dockerfile, re.MULTILINE))
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    services = workflow["jobs"]["build-service-images"]["strategy"]["matrix"]["service"]
    assert targets == {"base", *(service["target"] for service in services)}
    for line in dockerfile.splitlines():
        if line.startswith("COPY "):
            for source in shlex.split(line)[1:-1]:
                assert (ROOT / source).exists(), source

    compose_text = (ROOT / "docker-compose.services.yml").read_text(encoding="utf-8")
    compose = yaml.safe_load(compose_text)["services"]
    assert set(compose) == {"gateway", "connector", "smoke"}
    smoke = compose["smoke"]
    assert smoke["image"] == compose["gateway"]["image"]
    assert smoke["build"] == compose["gateway"]["build"]
    assert smoke["command"] == ["python3", "-m", "runtime.service_mesh_smoke"]
    assert smoke["depends_on"] == {
        "gateway": {"condition": "service_healthy"},
        "connector": {"condition": "service_healthy"},
    }
    gateway_stage = dockerfile.split("FROM base AS gateway\n", 1)[1].split("\nFROM ", 1)[0]
    assert "runtime/service_mesh_smoke.py" in gateway_stage
    for service in compose.values():
        assert service["build"]["target"] in targets
    gateway_entrypoint = (ROOT / "deploy/entrypoint-gateway.sh").read_text(encoding="utf-8")
    for asset in (dockerfile, compose_text, gateway_entrypoint):
        assert "AIOPS_DIAGNOSIS" not in asset
    for name in ("diagnosis", "hermes"):
        assert not (ROOT / f"deploy/entrypoint-{name}.sh").exists()


@pytest.mark.parametrize("failed_probe", [None, "gateway", "connector", "connectivity", "unreachable"])
def test_compose_smoke_process_checks_current_probes_and_failure_exit(failed_probe: str | None) -> None:
    # Exercise the exact module command from Compose, with only network/time controlled.
    script = """
import io
import json
import runpy
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, sys.argv[1])
failed = json.loads(sys.argv[2])
urls = {
    'http://gateway:8080/healthz': 'gateway',
    'http://connector:8081/healthz': 'connector',
    'http://gateway:8080/connectivity/connector': 'connectivity',
}
seen = set()
def response(url, **kwargs):
    probe = urls[url]  # Any stale or unexpected probe fails without network I/O.
    seen.add(url)
    if failed == 'unreachable' and probe == 'connectivity':
        raise urllib.error.URLError('controlled peer unavailable')
    payload = {'status': 'unavailable' if failed == probe else 'ok'}
    if probe == 'connectivity':
        payload.update(peer='connector', peer_status='ok')
    return io.BytesIO(json.dumps(payload).encode())
urllib.request.urlopen = response
ticks = iter(range(1000))
time.monotonic = lambda: next(ticks)
time.sleep = lambda _: None
try:
    runpy.run_module('runtime.service_mesh_smoke', run_name='__main__')
finally:
    print('probe-urls:' + json.dumps(sorted(seen)))
"""
    completed = subprocess.run(
        [
            "bash", str(ROOT / "deploy/entrypoint-gateway.sh"),
            sys.executable, "-I", "-S", "-B", "-c", script, str(ROOT), json.dumps(failed_probe),
        ],
        cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        text=True, capture_output=True, timeout=10, check=False,
    )
    if failed_probe is None:
        assert completed.returncode == 0, completed.stderr
        assert "gateway/connector smoke passed" in completed.stdout
        observed = json.loads(completed.stdout.split("probe-urls:", 1)[1])
        assert observed == sorted([
            "http://gateway:8080/healthz", "http://connector:8081/healthz",
            "http://gateway:8080/connectivity/connector",
        ])
    else:
        assert completed.returncode != 0
        assert "gateway/connector smoke failed" in completed.stderr
        assert "gateway/connector smoke passed" not in completed.stdout
        expected_error = {
            "gateway": "gateway health returned non-ok payload",
            "connector": "connector health returned non-ok payload",
            "connectivity": "gateway to connector returned non-ok payload",
            "unreachable": "did not become ready: <urlopen error controlled peer unavailable>",
        }
        assert expected_error[failed_probe] in completed.stderr
