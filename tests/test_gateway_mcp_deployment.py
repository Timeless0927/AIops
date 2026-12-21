from pathlib import Path

import yaml

from bootstrap_service import SECRET_KEYS
from tests.pilot_manifest_support import resources


def test_mcp_registry_secret_is_bootstrapped_and_required_by_gateway() -> None:
    assert SECRET_KEYS["aiops-mcp-encryption"] == ("key",)

    pilot = resources()
    gateway = pilot[("Deployment", "aiops-gateway")]["spec"]["template"]["spec"]
    mounted = {
        volume["secret"]["secretName"]: {item["key"] for item in volume["secret"].get("items", [])}
        for volume in gateway["volumes"]
        if "secret" in volume
    }
    assert mounted["aiops-mcp-encryption"] == {"key"}
    readiness = " ".join(gateway["containers"][0]["readinessProbe"]["exec"]["command"])
    assert "aiops-mcp-encryption" in readiness
    assert ".data.key" in readiness

    role = pilot[("Role", "aiops-gateway-secret-readiness")]
    assert "aiops-mcp-encryption" in role["rules"][0]["resourceNames"]
    bootstrap = pilot[("Role", "aiops-bootstrap")]
    assert "aiops-mcp-encryption" in bootstrap["rules"][0]["resourceNames"]

    examples = {
        doc["metadata"]["name"]: doc
        for doc in yaml.safe_load_all(Path("deploy/k8s/base/secret.example.yaml").read_text(encoding="utf-8"))
        if doc
    }
    assert set(examples["aiops-mcp-encryption"]["stringData"]) == {"key"}


def test_mcp_network_policies_allow_only_gateway_registry_and_reads() -> None:
    pilot = resources()
    for name in ("prometheus", "loki", "topology"):
        policy = pilot[("NetworkPolicy", f"aiops-mcp-{name}-internal")]
        callers = {
            source["podSelector"]["matchLabels"]["app.kubernetes.io/name"]
            for source in policy["spec"]["ingress"][0]["from"]
        }
        assert callers == {"aiops-gateway"}


def test_topology_storage_is_independent_of_diagnosis() -> None:
    base = {
        (doc["kind"], doc["metadata"]["name"]): doc
        for filename in ("pvc.yaml", "deployment.yaml")
        for doc in yaml.safe_load_all(Path("deploy/k8s/base", filename).read_text(encoding="utf-8"))
        if doc
    }
    pvc = base[("PersistentVolumeClaim", "aiops-topology-data")]
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert pvc["spec"]["resources"]["requests"]["storage"] == "1Gi"
    assert ("PersistentVolumeClaim", "aiops-diagnosis-data") not in base

    claim_users: dict[str, list[str]] = {}
    for (kind, name), resource in base.items():
        if kind != "Deployment":
            continue
        pod = resource["spec"]["template"]["spec"]
        for volume in pod.get("volumes", []):
            claim = volume.get("persistentVolumeClaim", {}).get("claimName")
            if claim:
                claim_users.setdefault(claim, []).append(name)
    assert claim_users["aiops-topology-data"] == ["aiops-mcp-topology"]
    assert "aiops-diagnosis-data" not in claim_users

    topology = base[("Deployment", "aiops-mcp-topology")]["spec"]["template"]["spec"]
    container = topology["containers"][0]
    env = {entry["name"]: entry.get("value") for entry in container["env"]}
    assert env["AIOPS_TOPOLOGY_DB_PATH"] == "/data/aiops/topology.db"
    mount = next(item for item in container["volumeMounts"] if item["mountPath"] == "/data")
    volume = next(item for item in topology["volumes"] if item["name"] == mount["name"])
    assert volume["persistentVolumeClaim"]["claimName"] == "aiops-topology-data"
    assert not mount.get("readOnly", False)


def test_retired_diagnosis_identity_is_absent_from_deployment_closure() -> None:
    pilot = resources()
    assert all("aiops-diagnosis" not in str(resource) for resource in pilot.values())
    config = pilot[("ConfigMap", "aiops-runtime-config")]["data"]
    assert not any(key.startswith("AIOPS_DIAGNOSIS_") for key in config)
    reviewers = pilot[("ClusterRoleBinding", "aiops-token-reviewer")]["subjects"]
    assert {subject["name"] for subject in reviewers} == {
        "aiops-gateway", "aiops-notification", "aiops-mcp-prometheus",
        "aiops-mcp-loki", "aiops-mcp-topology",
    }
