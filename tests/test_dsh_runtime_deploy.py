from __future__ import annotations

from pathlib import Path

import yaml


ROOT = Path(__file__).parents[1]


def _documents(path: str):
    return [doc for doc in yaml.safe_load_all((ROOT / path).read_text()) if doc]


def test_runtime_manifest_uses_model_provider_owner_and_listener_probes():
    documents = _documents("deploy/dsh/runtime.yaml")
    deployment = next(doc for doc in documents if doc.get("kind") == "Deployment")
    pod = deployment["spec"]["template"]["spec"]
    container = pod["containers"][0]
    args = set(container["args"])

    assert "--model-url=https://aiops-dsh-model-proxy:9443" not in args
    assert "--model-provider-db=/data/model-provider.db" in args
    assert "--model-provider-key-file=/model-provider-secrets/model-provider.key" in args
    assert "--approved-model-targets=/model-config/approved-model-targets.json" in args
    assert "--shutdown-drain-seconds=15" in args
    assert pod["terminationGracePeriodSeconds"] == 45
    assert pod["securityContext"]["fsGroup"] == 10001
    assert all("tcpSocket" in container[name] for name in ("startupProbe", "readinessProbe", "livenessProbe"))
    assert "httpGet" not in container["readinessProbe"]

    mounts = {mount["name"]: mount for mount in container["volumeMounts"]}
    assert mounts["model-provider-secrets"]["readOnly"] is True
    assert mounts["model-config"]["readOnly"] is True
    volumes = {volume["name"]: volume for volume in pod["volumes"]}
    assert volumes["model-provider-secrets"]["secret"]["secretName"] == "aiops-dsh-model-provider"
    assert volumes["model-provider-secrets"]["secret"]["defaultMode"] == 0o440
    assert volumes["model-config"]["configMap"]["name"] == "aiops-dsh-approved-model-targets"
    assert volumes["model-config"]["configMap"]["defaultMode"] == 0o444


def test_runtime_egress_only_allows_gateway_callback_dns_and_opt_in_model():
    documents = _documents("deploy/dsh/runtime.yaml")
    policy = next(doc for doc in documents if doc.get("kind") == "NetworkPolicy")
    rules = policy["spec"]["egress"]
    assert len(rules) == 2
    callback = next(rule for rule in rules if rule["ports"] == [{"protocol": "TCP", "port": 8443}])
    assert callback["to"] == [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "aiops-gateway"}}}]
    dns = next(rule for rule in rules if {entry["port"] for entry in rule["ports"]} == {53})
    assert dns["to"] == [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                          "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}]
    assert {entry["protocol"] for entry in dns["ports"]} == {"TCP", "UDP"}

    model_policy = _documents("deploy/dsh/model-egress.example.yaml")[0]["spec"]
    model_rule = next(rule for rule in model_policy["egress"]
                      if rule["ports"] == [{"protocol": "TCP", "port": 28090}])
    target = model_rule["to"][0]
    assert target["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"] == "aiops-dsh-i2"
    assert target["podSelector"]["matchLabels"]["app"] == "aiops-dsh-model-fixture"


def test_tool_callback_mounts_are_separate_read_only_and_default_disabled():
    runtime = next(doc for doc in _documents("deploy/dsh/runtime.yaml") if doc["kind"] == "Deployment")
    pod = runtime["spec"]["template"]["spec"]
    container = pod["containers"][0]
    assert not any(argument.startswith("--gateway-tool-") for argument in container["args"])
    mounts = {item["name"]: item for item in container["volumeMounts"]}
    volumes = {item["name"]: item for item in pod["volumes"]}
    assert mounts["gateway-tool-identity"]["readOnly"] is True
    assert mounts["gateway-tool-ca"]["readOnly"] is True
    identity = volumes["gateway-tool-identity"]["secret"]
    assert identity == {"secretName": "aiops-dsh-tool-callback-signing", "optional": True, "defaultMode": 0o440,
                        "items": [{"key": "signing-key.pem", "path": "signing-key.pem"}]}
    assert volumes["gateway-tool-ca"]["configMap"]["name"] == "aiops-gateway-tool-callback-ca"
    assert volumes["gateway-tool-ca"]["configMap"]["optional"] is True

    gateway = _documents("deploy/k8s/dsh-tool-callback.patch.yaml")[0]
    pod = gateway["spec"]["template"]["spec"]
    container = pod["containers"][0]
    env = {item["name"]: item for item in container["env"]}
    assert env["AIOPS_DSH_TOOL_PROXY_ENABLED"]["value"] == "false"
    assert env["AIOPS_GATEWAY_TOOL_CALLBACK_PORT"]["value"] == "8443"
    assert env["AIOPS_DSH_TOOL_CALLBACK_KEYS"]["valueFrom"]["configMapKeyRef"]["name"] == "aiops-dsh-tool-callback-public"
    assert container["volumeMounts"] == [{"name": "dsh-tool-callback-tls", "mountPath": "/dsh-tool-callback-tls", "readOnly": True}]
    assert pod["volumes"][0]["secret"]["secretName"] == "aiops-gateway-tool-callback-tls"
    assert pod["volumes"][0]["secret"]["defaultMode"] == 0o400
    assert "signing-key.pem" not in str(gateway)


def test_gateway_callback_is_cluster_internal_and_ingress_patch_preserves_existing_ports():
    service = _documents("deploy/k8s/dsh-tool-callback-service.yaml")[0]
    assert service["spec"] == {"type": "ClusterIP", "selector": {"app.kubernetes.io/name": "aiops-gateway"},
                              "ports": [{"name": "dsh-tools", "port": 8443, "targetPort": "dsh-tools", "protocol": "TCP"}]}
    patch = _documents("deploy/k8s/dsh-tool-callback-ingress.patch.yaml")[0]
    assert len(patch) == 1 and patch[0]["op"] == "add" and patch[0]["path"] == "/spec/ingress/-"
    rule = patch[0]["value"]
    assert rule == {"from": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "aiops-dsh-runtime"}}}],
                    "ports": [{"protocol": "TCP", "port": 8443}]}
    original = _documents("deploy/k8s/pilot/gateway-networkpolicy.yaml")[0]
    assert original["metadata"]["name"] == "aiops-gateway-internal"
    assert all(entry["port"] == 8080 for item in original["spec"]["ingress"] for entry in item["ports"])
    # These fragments require deliberate integration and cannot enable the
    # callback just by building any currently checked-in kustomization.
    for path in (ROOT / "deploy" / "k8s").rglob("kustomization.yaml"):
        assert "dsh-tool-callback" not in path.read_text()
