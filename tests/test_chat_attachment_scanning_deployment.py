"""Optional attachment scanning contract through offline Kustomize output."""

from __future__ import annotations

import os
import re
import subprocess
from ipaddress import ip_address, ip_network
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
K8S = ROOT / "deploy/k8s"
SCANNER = "aiops-chat-attachment-scanner"
LABEL = "app.kubernetes.io/name"
IMAGE = (
    "docker.m.daocloud.io/clamav/clamav@sha256:"
    "4de20bd9ab45a4b763c5412b769217ef5082572ebc8a63aff1a77943419e5dd8"
)
ROOTS = {
    "base": "aiops",
    ".": "aiops",
    "pilot": "aiops-system",
    "overlays/rc-bundled-digest": "aiops-dev",
    "overlays/dsh-closed": "aiops-system",
    "overlays/dev-disabled": "aiops-dev",
    "overlays/dev-bundled": "aiops-dev",
    "overlays/dev-external": "aiops-dev",
    "overlays/dev-remediation-rbac": "aiops-dev",
    "overlays/console-next-mvp": "aiops-console-next-mvp",
}


def _render(path: Path) -> dict:
    result = subprocess.run(
        ["kubectl", "kustomize", str(path)],
        check=True, capture_output=True, text=True,
    )
    docs = [item for item in yaml.safe_load_all(result.stdout) if item]
    resources = {(item["kind"], item["metadata"]["name"]): item for item in docs}
    assert len(resources) == len(docs), "duplicate resource identities"
    return resources


def _pod(resources: dict, name: str) -> dict:
    return resources["Deployment", name]["spec"]["template"]["spec"]


def _matches(selector: dict, labels: dict) -> bool:
    if any(labels.get(key) != value for key, value in selector.get("matchLabels", {}).items()):
        return False
    for expression in selector.get("matchExpressions", []):
        key, operator = expression["key"], expression["operator"]
        if operator == "In" and labels.get(key) not in expression["values"]:
            return False
        if operator == "NotIn" and labels.get(key) in expression["values"]:
            return False
        if operator == "Exists" and key not in labels:
            return False
        if operator == "DoesNotExist" and key in labels:
            return False
    return True


def _allows(policy: dict, direction: str, namespace: str, labels: dict, port: int,
            protocol: str = "TCP", peer_ip: str = "10.42.0.10") -> bool:
    """Evaluate Pod peers for the rendered flow, with implicit deny otherwise."""
    peer_key = "from" if direction == "ingress" else "to"
    for rule in policy["spec"].get(direction, []):
        if rule.get("ports") and not any(
            p.get("protocol", "TCP") == protocol and p["port"] <= port <= p.get("endPort", p["port"])
            for p in rule["ports"]
        ):
            continue
        if not rule.get(peer_key):
            return True
        for peer in rule.get(peer_key, []):
            if "ipBlock" in peer:
                block, address = peer["ipBlock"], ip_address(peer_ip)
                if address in ip_network(block["cidr"]) and not any(
                    address in ip_network(cidr) for cidr in block.get("except", [])
                ):
                    return True
                continue
            ns = peer.get("namespaceSelector")
            if ns is None and namespace != policy["metadata"]["namespace"]:
                continue
            if ns is not None and not _matches(ns, {"kubernetes.io/metadata.name": namespace}):
                continue
            if _matches(peer.get("podSelector", {}), labels):
                return True
    return False


def _admitted(resources, direction, namespace, own_labels, peer_namespace, peer_labels, port,
              protocol="TCP", peer_ip="10.42.0.10"):
    selected = [
        policy
        for (kind, _), policy in resources.items()
        if kind == "NetworkPolicy" and policy["metadata"]["namespace"] == namespace
        and direction.title() in policy["spec"]["policyTypes"]
        and _matches(policy["spec"]["podSelector"], own_labels)
    ]
    # Kubernetes leaves a direction unisolated until a policy selects that Pod.
    return not selected or any(
        _allows(policy, direction, peer_namespace, peer_labels, port, protocol, peer_ip)
        for policy in selected
    )


@pytest.mark.parametrize("root,namespace", ROOTS.items())
def test_default_roots_keep_attachments_without_a_scanner_dependency(root, namespace):
    resources = _render(K8S / root)
    if root == "overlays/dev-remediation-rbac":
        assert {kind for kind, _ in resources} <= {"Namespace", "Role", "RoleBinding"}
        assert not any("scanner" in name for _, name in resources)
        return  # This is a standalone RBAC extension, not a base consumer.
    config = resources["ConfigMap", "aiops-runtime-config"]["data"]
    assert config["AIOPS_CHAT_SCANNER_ENABLED"] == "false"
    assert config["AIOPS_CHAT_SCANNER_HOST"] == ""
    assert config["AIOPS_CHAT_SCANNER_PORT"] == "3310"
    assert config["AIOPS_CHAT_SCANNER_TIMEOUT"] == "5"
    assert not any("scanner" in name for _, name in resources)
    gateway = _pod(resources, "aiops-gateway")
    assert [item["name"] for item in gateway["containers"]] == ["gateway"]
    assert not gateway.get("initContainers")
    assert not any("clam" in item["name"] or "scanner" in item["name"]
                   for item in gateway["volumes"])
    container = gateway["containers"][0]
    assert "scanner" not in yaml.safe_dump(container).lower()
    assert container["livenessProbe"]["httpGet"]["path"] == "/healthz"
    readiness = container["readinessProbe"]
    assert "/readyz" in yaml.safe_dump(readiness)
    assert next(item for item in gateway["volumes"] if item["name"] == "data") == {
        "name": "data", "persistentVolumeClaim": {"claimName": "aiops-gateway-data"},
    }
    assert {"identity-config", "internal-identity"} <= {item["name"] for item in gateway["volumes"]}
    assert resources["Deployment", "aiops-gateway"]["metadata"]["namespace"] == namespace
    if root == "overlays/dsh-closed":
        metrics = next(item for item in _pod(resources, "aiops-loki")["containers"]
                       if item["name"] == "storage-metrics")
        assert metrics["imagePullPolicy"] == "Never"
        assert metrics["image"] == container["image"]


@pytest.mark.parametrize("root,namespace", ROOTS.items())
def test_one_component_enables_independent_scanning_in_every_namespace(root, namespace, tmp_path):
    # Resolve /tmp -> /private/tmp before computing portable local directory refs.
    combination = tmp_path.resolve()
    settings = {
        "apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
        "namespace": namespace,
        "resources": [os.path.relpath(K8S / root, combination)],
    }
    if root == "overlays/dev-remediation-rbac":
        settings["resources"].append(os.path.relpath(K8S / "base", combination))
    (combination / "kustomization.yaml").write_text(yaml.safe_dump(settings))
    original = _render(combination)
    settings["components"] = [os.path.relpath(K8S / "attachment-scanner", combination)]
    (combination / "kustomization.yaml").write_text(yaml.safe_dump(settings))
    resources = _render(combination)
    gateway_labels = resources["Deployment", "aiops-gateway"]["spec"]["template"]["metadata"]["labels"]
    for candidate in (original, resources):
        assert _admitted(candidate, "egress", namespace, gateway_labels,
                         namespace, {LABEL: "custom-notification"}, 18086), (
            "Enabling scanning must preserve an unisolated custom core endpoint"
        )
    added = {
        ("Deployment", SCANNER), ("Service", SCANNER),
        ("NetworkPolicy", SCANNER),
    }
    assert set(resources) == set(original) | added
    for identity, resource in original.items():
        if identity != ("ConfigMap", "aiops-runtime-config"):
            assert resources[identity] == resource, identity
    config = resources["ConfigMap", "aiops-runtime-config"]["data"]
    expected_config = dict(original["ConfigMap", "aiops-runtime-config"]["data"])
    expected_config.update(AIOPS_CHAT_SCANNER_ENABLED="true", AIOPS_CHAT_SCANNER_HOST=SCANNER)
    assert config == expected_config
    for identity in added:
        assert resources[identity]["metadata"]["namespace"] == namespace

    pod = _pod(resources, SCANNER)
    assert pod["automountServiceAccountToken"] is False
    assert not pod.get("initContainers")
    assert not pod.get("envFrom")
    assert pod["volumes"] == [{"name": "signatures", "emptyDir": {"sizeLimit": "512Mi"}}]
    assert len(pod["containers"]) == 1
    scanner = pod["containers"][0]
    assert scanner["image"] == IMAGE
    assert not scanner.get("envFrom")
    assert scanner["volumeMounts"] == [{"name": "signatures", "mountPath": "/var/lib/clamav"}]
    assert {item["name"]: item["value"] for item in scanner["env"]} == {
        "CLAMD_CONF_TCPAddr": "0.0.0.0", "CLAMD_CONF_FailIfCvdOlderThan": "7",
    }
    for key in ("startupProbe", "readinessProbe", "livenessProbe"):
        command = scanner[key]["exec"]["command"]
        assert "PING" in command[-1] and "PONG" in command[-1]
        assert "127.0.0.1 3310" in command[-1]
    service = resources["Service", SCANNER]["spec"]
    assert service["type"] == "ClusterIP"
    assert not {"externalIPs", "loadBalancerIP"} & set(service)
    labels = resources["Deployment", SCANNER]["spec"]["template"]["metadata"]["labels"]
    assert _matches(service["selector"], labels)
    assert service["ports"] == [{"name": "clamav", "protocol": "TCP", "port": 3310, "targetPort": "clamav"}]
    assert scanner["ports"] == [{"containerPort": 3310, "name": "clamav"}]

    ingress = resources["NetworkPolicy", SCANNER]
    assert _matches(ingress["spec"]["podSelector"], labels)
    assert ingress["spec"]["policyTypes"] == ["Ingress", "Egress"]
    assert _allows(ingress, "ingress", namespace, gateway_labels, 3310)
    assert _admitted(resources, "ingress", namespace, labels, namespace, gateway_labels, 3310)
    assert _admitted(resources, "egress", namespace, gateway_labels, namespace, labels, 3310)
    for peer_namespace, peer_labels, port in (
        ("other-namespace", gateway_labels, 3310),
        (namespace, {LABEL: "aiops-console"}, 3310),
        (namespace, gateway_labels, 8080),
    ):
        assert not _allows(ingress, "ingress", peer_namespace, peer_labels, port)
        assert not _admitted(resources, "ingress", namespace, labels,
                             peer_namespace, peer_labels, port)
    assert not _admitted(resources, "ingress", namespace, labels,
                         namespace, gateway_labels, 3310, "UDP")
    # Replies to admitted connections need no scanner-initiated Gateway rule.
    assert not _allows(ingress, "egress", namespace, gateway_labels, 8080)


@pytest.mark.parametrize("root,namespace", [
    ("base", "aiops"), ("pilot", "aiops-system"),
    ("overlays/rc-bundled-digest", "aiops-dev"),
    ("overlays/console-next-mvp", "aiops-console-next-mvp"),
])
def test_existing_egress_boundary_only_gains_explicit_scanner_permission(root, namespace, tmp_path):
    combination = tmp_path.resolve()
    existing_policies = [
        {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
         "metadata": {"name": "existing-default-deny"},
         "spec": {"podSelector": {}, "policyTypes": ["Egress"], "egress": []}},
        {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
         "metadata": {"name": "existing-custom-core"},
         "spec": {"podSelector": {"matchLabels": {LABEL: "aiops-gateway"}},
                  "policyTypes": ["Egress"], "egress": [{
                      "to": [{"podSelector": {"matchLabels": {LABEL: "custom-notification"}}}],
                      "ports": [{"protocol": "TCP", "port": 18086}],
                  }]}},
    ]
    (combination / "existing-network.yaml").write_text(yaml.safe_dump_all(existing_policies))
    settings = {
        "apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
        "namespace": namespace,
        "resources": [os.path.relpath(K8S / root, combination), "existing-network.yaml"],
    }
    entry = combination / "kustomization.yaml"
    entry.write_text(yaml.safe_dump(settings))
    before = _render(combination)
    settings["components"] = [os.path.relpath(K8S / "attachment-scanner", combination)]
    entry.write_text(yaml.safe_dump(settings))
    enabled = _render(combination)
    gateway = {LABEL: "aiops-gateway"}
    scanner = {LABEL: SCANNER}

    def core_boundary(resources):
        assert _admitted(resources, "egress", namespace, gateway,
                         namespace, {LABEL: "custom-notification"}, 18086)
        for port in (443, 6443, 18086):
            assert not _admitted(resources, "egress", namespace, gateway,
                                 "unrelated", {}, port, peer_ip="203.0.113.10")
        assert not _admitted(resources, "egress", namespace, gateway,
                             namespace, scanner, 3311)
        assert not _admitted(resources, "egress", namespace, gateway,
                             "other-namespace", scanner, 3310)
        assert not _admitted(resources, "egress", namespace, gateway,
                             namespace, {LABEL: "unapproved-peer"}, 3310)

    core_boundary(before)
    core_boundary(enabled)
    assert not _admitted(enabled, "egress", namespace, gateway, namespace, scanner, 3310)

    # Exercise the actual operator fragment, not a second test-owned allow rule.
    instructions = (K8S / "README.md").read_text(encoding="utf-8")
    fragment = next(block for block in re.findall(r"```yaml\n(.*?)```", instructions, re.S)
                    if "name: aiops-gateway-scanner-egress" in block)
    (combination / "scanner-permission.yaml").write_text(fragment)
    settings["resources"].append("scanner-permission.yaml")
    entry.write_text(yaml.safe_dump(settings))
    permitted = _render(combination)
    core_boundary(permitted)
    assert _admitted(permitted, "egress", namespace, gateway, namespace, scanner, 3310)
    assert _admitted(permitted, "ingress", namespace, scanner, namespace, gateway, 3310)
    assert not _admitted(permitted, "egress", namespace, gateway,
                         namespace, scanner, 3310, "UDP")
    for identity, policy in before.items():
        if identity[0] == "NetworkPolicy":
            assert permitted[identity] == policy, "Existing network configuration must be preserved"
