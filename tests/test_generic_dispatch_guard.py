"""Domain vocabulary must stay outside the seven generic production owners."""
from pathlib import Path
import re

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCES = (
    "apps/aiops_k8s_gateway/tool_access.py",
    "apps/aiops_k8s_gateway/tool_registry.py",
    "apps/aiops_k8s_gateway/tool_display_spec.py",
    "apps/aiops_k8s_gateway/resource_scope.py",
    "apps/aiops_k8s_gateway/resource_types.py",
    "apps/aiops_dsh_runtime/tool_proxy.js",
    "apps/aiops_dsh_runtime/native_history_query.js",
)
# Scan complete source, including comments/string literals. No source scrubbing,
# adapter allowlist or exemptions inside a generic owner.
FORBIDDEN = re.compile(
    r"\bDeployment\b|(?i:k8s|kubectl|netdev_interfaces|netdev_bounce_interface|netdev_bounce_receipt"
    r"|get_service_topology|get_prometheus_metrics|get_loki_logs|query_prometheus|query_loki)",
)


@pytest.mark.parametrize("source", SOURCES)
def test_generic_dispatch_has_no_domain_vocabulary(source):
    text = (ROOT / source).read_text()
    matches = [(number, match.group()) for number, line in enumerate(text.splitlines(), 1)
               for match in FORBIDDEN.finditer(line)]
    assert not matches, f"{source}: domain behavior belongs in its Provider Adapter: {matches}"


@pytest.mark.parametrize("token", ["k8s", "Deployment", "kubectl", "netdev_interfaces",
    "netdev_bounce_interface", "netdev_bounce_receipt", "get_service_topology", "query_loki"])
def test_generic_dispatch_guard_detects_domain_in_code_and_comments(token):
    assert FORBIDDEN.search(f"// {token}\nconst name = '{token}'")


def test_generic_dispatch_guard_preserves_frozen_generic_contract_fields():
    assert not FORBIDDEN.search("deployment_target_id deployment_target_id_json")
