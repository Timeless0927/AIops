"""Opt-in DSH deployment contract, checked through local Kustomize output."""

from __future__ import annotations

import subprocess
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

import yaml

from tests.pilot_manifest_support import resources as pilot_resources

ROOT = Path(__file__).parents[1]
OVERLAY = Path("deploy/k8s/overlays/dsh-closed")

# Exact local export repository names and manifest digests (no Registry publication).
IMAGES = {
    "aiops-dsh-runtime": (
        "docker.io/library/d-linux-proxy@"
        "sha256:1fa5ef9c0d24c0e2a9cfeb9e2597cefcf7b17b8df63ebf86f2610a1f295735eb"
    ),
    "aiops-gateway": (
        "docker.io/library/aiops-gateway-local@"
        "sha256:76e2fc8e160f4e4c2f50bf20d18729a35a016b512fb987d8168d04c509c0240d"
    ),
    "aiops-console": (
        "docker.io/library/aiops-console-local@"
        "sha256:43653156b244aebd7f3013b85fb77c1e1c8243520cf718fbdff9f925e39bd6a2"
    ),
    "aiops-connector": (
        "docker.io/library/aiops-connectors-local@"
        "sha256:f8d4321813cf355e88213eba83cde0f181d1881617c592a6253efa7f49e57a08"
    ),
    "aiops-notification": (
        "docker.io/library/aiops-notification-local@"
        "sha256:370e4d498d99a5390dc9a1459c408d7503b203bf3c092df87a9664962f7a0fd8"
    ),
    "aiops-mcp-prometheus": (
        "docker.io/library/aiops-mcp-prometheus-local@"
        "sha256:bf2c70b6b7e0087db71ac85e7a8554a85232fa83c3fe16c700041659ef81abda"
    ),
    "aiops-mcp-loki": (
        "docker.io/library/aiops-mcp-loki-local@"
        "sha256:cdbf853305ae6a95d8281b75f7b59d2356f7954176e88f5c582c2ce647deabbc"
    ),
    "aiops-mcp-topology": (
        "docker.io/library/aiops-mcp-topology-local@"
        "sha256:4a196d4cf2e71dcb497d80cce3837901f9cb9154f2b2ef745f322a02a77c1dc7"
    ),
}


@lru_cache
def _resources() -> dict[tuple[str, str], dict]:
    result = subprocess.run(
        ["kubectl", "kustomize", str(OVERLAY)], cwd=ROOT,
        check=True, capture_output=True, text=True,
    )
    documents = [item for item in yaml.safe_load_all(result.stdout) if item]
    resources = {(item["kind"], item["metadata"]["name"]): item for item in documents}
    assert len(resources) == len(documents), "duplicate resource identities"
    return resources


def _pod(name: str) -> dict:
    return _resources()[("Deployment", name)]["spec"]["template"]["spec"]


def test_closed_overlay_composes_existing_runtime_without_changing_pilot():
    resources, pilot = _resources(), pilot_resources()
    added = {
        ("Deployment", "aiops-dsh-runtime"),
        ("Service", "aiops-dsh-runtime"),
        ("PersistentVolumeClaim", "aiops-dsh-data"),
        ("NetworkPolicy", "aiops-dsh-runtime"),
    }
    assert set(resources) == set(pilot) | added
    assert not added & set(pilot)
    for identity, resource in pilot.items():
        if identity == ("Deployment", "aiops-gateway"):
            continue  # Forward identity/profile deltas are checked separately below.
        expected = deepcopy(resource)
        kind, name = identity
        if (kind == "Deployment" and name in IMAGES) or identity == ("Job", "aiops-bootstrap"):
            container = expected["spec"]["template"]["spec"]["containers"][0]
            container["image"] = IMAGES["aiops-gateway" if kind == "Job" else name]
            container["imagePullPolicy"] = "Never"
        if identity == ("Deployment", "aiops-loki"):
            container = next(item for item in expected["spec"]["template"]["spec"]["containers"]
                             if item["name"] == "storage-metrics")
            container["image"] = IMAGES["aiops-gateway"]
            container["imagePullPolicy"] = "Never"
        assert resources[identity] == expected, identity
    for (kind, _), resource in resources.items():
        if kind not in {"Namespace", "ClusterRole", "ClusterRoleBinding"}:
            assert resource["metadata"]["namespace"] == "aiops-system"

    assert _pod("aiops-dsh-runtime")["volumes"][0] == {
        "name": "data", "persistentVolumeClaim": {"claimName": "aiops-dsh-data"},
    }
    claim_users: dict[str, list[str]] = {}
    for (kind, name), resource in resources.items():
        if kind != "Deployment":
            continue
        for volume in resource["spec"]["template"]["spec"].get("volumes", []):
            claim = volume.get("persistentVolumeClaim", {}).get("claimName")
            if claim:
                claim_users.setdefault(claim, []).append(name)
    assert claim_users["aiops-dsh-data"] == ["aiops-dsh-runtime"]
    assert claim_users["aiops-topology-data"] == ["aiops-mcp-topology"]
    assert ("PersistentVolumeClaim", "aiops-diagnosis-data") not in resources



def test_gateway_forward_identity_and_profile_mounts_are_exact():
    resources = _resources()
    pod = _pod("aiops-gateway")
    gateway = next(item for item in pod["containers"] if item["name"] == "gateway")
    env = {item["name"]: item for item in gateway["env"]}
    expected = {
        "AIOPS_DSH_RUNTIME_URL": "https://aiops-dsh-runtime:8086",
        "AIOPS_DSH_KEY_ID": "dsh-gateway-1",
        "AIOPS_DSH_SIGNING_KEY_PATH": "/dsh-runtime-identity/signing-key.pem",
        "AIOPS_DSH_CA_PATH": "/dsh-runtime-ca/ca.crt",
        "AIOPS_DSH_PROFILE_MANIFEST_PATH": "/dsh-runtime-profile/gateway-profile.json",
    }
    assert {key: env[key]["value"] for key in expected} == expected
    volumes = {item["name"]: item for item in pod["volumes"]}
    mounts = {item["name"]: item for item in gateway["volumeMounts"]}
    external = {
        "dsh-runtime-identity": ("secret", "secretName", "aiops-gateway-dsh-signing", 0o440,
                                 [{"key": "signing-key.pem", "path": "signing-key.pem"}]),
        "dsh-runtime-ca": ("configMap", "name", "aiops-dsh-runtime-ca", 0o444,
                           [{"key": "ca.crt", "path": "ca.crt"}]),
        "dsh-runtime-profile": ("configMap", "name", "aiops-dsh-profile", 0o444,
                                [{"key": "gateway-profile.json", "path": "gateway-profile.json"}]),
    }
    for name, (kind, field, object_name, mode, items) in external.items():
        assert volumes[name] == {"name": name, kind: {
            field: object_name, "optional": False, "defaultMode": mode, "items": items,
        }}
        assert mounts[name] == {"name": name, "mountPath": f"/{name}", "readOnly": True}
        assert ("Secret" if kind == "secret" else "ConfigMap", object_name) not in resources
    assert not any(item.get("persistentVolumeClaim", {}).get("claimName") == "aiops-dsh-data"
                   for item in pod["volumes"])

    runtime = _pod("aiops-dsh-runtime")
    runtime_volumes = {item["name"]: item for item in runtime["volumes"]}
    for name, kind, field, object_name in (
        ("config", "configMap", "name", "aiops-dsh-profile"),
        ("tls", "secret", "secretName", "aiops-dsh-runtime-tls"),
        ("model-provider-secrets", "secret", "secretName", "aiops-dsh-model-provider"),
        ("model-config", "configMap", "name", "aiops-dsh-approved-model-targets"),
    ):
        reference = runtime_volumes[name][kind]
        assert reference[field] == object_name
        assert reference.get("optional", False) is False
        assert ("Secret" if kind == "secret" else "ConfigMap", object_name) not in resources
    assert all("aiops-gateway-dsh-signing" != item.get("secret", {}).get("secretName")
               for item in runtime["volumes"])
    runtime_mounts = {item["name"]: item for item in runtime["containers"][0]["volumeMounts"]}
    assert all(runtime_mounts[name]["readOnly"] is True for name in (
        "config", "tls", "model-provider-secrets", "model-config",
    ))

    # Apart from image identity/pull policy, only six env entries and three read-only volumes change.
    original = pilot_resources()[("Deployment", "aiops-gateway")]["spec"]["template"]["spec"]
    assert {key: value for key, value in pod.items() if key not in {"containers", "volumes"}} == {
        key: value for key, value in original.items() if key not in {"containers", "volumes"}
    }
    original_gateway = next(item for item in original["containers"] if item["name"] == "gateway")
    assert {key: value for key, value in gateway.items() if key not in {"env", "volumeMounts", "image", "imagePullPolicy"}} == {
        key: value for key, value in original_gateway.items() if key not in {"env", "volumeMounts", "image", "imagePullPolicy"}
    }
    assert [item for item in gateway["env"] if item["name"] not in expected
            and item["name"] != "AIOPS_DSH_TOOL_PROXY_ENABLED"] == original_gateway["env"]
    assert [item for item in gateway["volumeMounts"] if item["name"] not in external] == original_gateway["volumeMounts"]
    assert [item for item in pod["volumes"] if item["name"] not in external] == original["volumes"]
    assert [item for item in pod["containers"] if item["name"] != "gateway"] == [
        item for item in original["containers"] if item["name"] != "gateway"
    ]


def test_closed_profile_keeps_callback_model_and_source_reads_disabled():
    resources = _resources()
    gateway = next(item for item in _pod("aiops-gateway")["containers"] if item["name"] == "gateway")
    env = {item["name"]: item for item in gateway["env"]}
    assert env["AIOPS_DSH_TOOL_PROXY_ENABLED"]["value"] == "false"
    assert not any(item["containerPort"] == 8443 for item in gateway["ports"])
    assert ("Service", "aiops-gateway-tool-callback") not in resources
    args = _pod("aiops-dsh-runtime")["containers"][0]["args"]
    assert not any(item.startswith(("--gateway-tool-", "--model-http-connect-proxy", "--model-url")) for item in args)
    assert "--approved-model-targets=/model-config/approved-model-targets.json" in args
    policy = resources[("NetworkPolicy", "aiops-dsh-runtime")]["spec"]
    assert policy["policyTypes"] == ["Ingress", "Egress"]
    assert policy["ingress"] == [{
        "from": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "aiops-gateway"}}}],
        "ports": [{"protocol": "TCP", "port": 8086}],
    }]
    assert policy["egress"] == [{
        "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
        "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
    }]
    runtime_labels = resources[("Deployment", "aiops-dsh-runtime")]["spec"]["template"]["metadata"]["labels"]
    selecting = [item for (kind, _), item in resources.items() if kind == "NetworkPolicy"
                 and "Egress" in item["spec"]["policyTypes"]
                 and all(runtime_labels.get(key) == value for key, value in item["spec"]["podSelector"].get("matchLabels", {}).items())]
    assert selecting == [resources[("NetworkPolicy", "aiops-dsh-runtime")]]
    for owner in ("aiops-gateway", "aiops-mcp-prometheus", "aiops-mcp-loki"):
        for container in _pod(owner)["containers"]:
            assert all(item["name"] != "AIOPS_OBSERVABILITY_CONFIG" for item in container.get("env", []))
            for entry in container.get("envFrom", []):
                reference = entry.get("configMapRef")
                if reference:
                    assert "AIOPS_OBSERVABILITY_CONFIG" not in resources[("ConfigMap", reference["name"])]["data"]
    assert all(item["name"] != "AUTOMATION_EXECUTION_AVAILABLE" for item in gateway["env"])


def test_runtime_listener_probes_do_not_claim_model_or_metrics_readiness():
    resources = _resources()
    deployment = resources[("Deployment", "aiops-dsh-runtime")]
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}
    pod = _pod("aiops-dsh-runtime")
    assert pod["automountServiceAccountToken"] is False
    assert {key: pod["securityContext"][key] for key in ("runAsUser", "runAsGroup", "fsGroup")} == {
        "runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001,
    }
    container = pod["containers"][0]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert container["securityContext"]["allowPrivilegeEscalation"] is False
    assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
    assert pod["terminationGracePeriodSeconds"] == 45
    assert "--shutdown-drain-seconds=15" in container["args"]
    assert {
        "--home=/data/dsh", "--workspace=/data/work", "--runtime-dir=/data/runtime",
        "--model-provider-db=/data/model-provider.db",
        "--model-provider-key-file=/model-provider-secrets/model-provider.key",
    } <= set(container["args"])
    for name in ("startupProbe", "readinessProbe", "livenessProbe"):
        assert container[name]["tcpSocket"] == {"port": 8086}
        assert not {"httpGet", "exec", "grpc"} & set(container[name])
    claim = resources[("PersistentVolumeClaim", "aiops-dsh-data")]["spec"]
    assert claim["accessModes"] == ["ReadWriteOnce"]
    assert claim["resources"]["requests"]["storage"] == "1Gi"
    assert resources[("Service", "aiops-dsh-runtime")]["spec"]["ports"] == [{"port": 8086, "targetPort": 8086}]
    assert "prometheus.io/scrape" not in deployment["spec"]["template"]["metadata"].get("annotations", {})
    config = resources[("ConfigMap", "aiops-prometheus-config")]["data"]["prometheus.yml"]
    jobs = {item["job_name"] for item in yaml.safe_load(config)["scrape_configs"]}
    assert {f"aiops-{name}" for name in (
        "gateway", "connector", "notification", "mcp-prometheus", "mcp-loki", "mcp-topology",
    )} <= jobs
    assert "aiops-dsh-runtime" not in jobs


def test_eight_process_images_and_bootstrap_use_exact_offline_manifest_references():
    for name, image in IMAGES.items():
        container = _pod(name)["containers"][0]
        assert container["image"] == image, name
        assert container["imagePullPolicy"] == "Never", name
    bootstrap = _resources()[("Job", "aiops-bootstrap")]["spec"]["template"]["spec"]["containers"][0]
    assert bootstrap["image"] == IMAGES["aiops-gateway"]
    assert bootstrap["imagePullPolicy"] == "Never"
    metrics = next(item for item in _pod("aiops-loki")["containers"] if item["name"] == "storage-metrics")
    assert metrics["image"] == IMAGES["aiops-gateway"]
    assert metrics["imagePullPolicy"] == "Never"
