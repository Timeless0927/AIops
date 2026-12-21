"""Deployment-owned exact Model Provider target admission; no network I/O."""
from __future__ import annotations

from urllib.parse import urlsplit

from aiops.contracts.dsh_model_provider import ModelProviderError


class ApprovedModelTargets:
    """A finite immutable deployment allowlist, independent of administrator input."""

    def __init__(self, targets: list[dict[str, str]]) -> None:
        if not isinstance(targets, list):
            raise ValueError("approved_model_targets must be a list")
        approved = set()
        for target in targets:
            if (not isinstance(target, dict)
                    or set(target) != {"endpoint", "endpoint_scope", "protocol"}
                    or target["protocol"] != "openai-completions"):
                raise ValueError("Invalid approved Model Provider target")
            approved.add(_target(target["endpoint"], target["endpoint_scope"]))
        self._approved = frozenset(approved)

    def require_allowed(self, endpoint: str, endpoint_scope: str) -> None:
        try:
            allowed = _target(endpoint, endpoint_scope) in self._approved
        except (TypeError, ValueError):
            allowed = False
        if not allowed:
            raise ModelProviderError("model_target_not_allowed", "Model Provider target is not approved")


def _target(endpoint: str, scope: str) -> tuple:
    if not isinstance(endpoint, str) or not isinstance(scope, str):
        raise ValueError("Invalid Model Provider target")
    parsed = urlsplit(endpoint)
    if (scope not in {"external", "cluster_internal"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or "*" in endpoint
            or parsed.path.endswith("/") or parsed.path.startswith("//")
            or any(part in {".", ".."} for part in parsed.path.split("/"))
            or "%" in parsed.path or "\\" in endpoint
            or any(ord(c) <= 32 or ord(c) == 127 for c in endpoint)):
        raise ValueError("Invalid Model Provider target")
    if scope == "external" and parsed.scheme != "https":
        raise ValueError("External Model Provider requires HTTPS")
    if scope == "cluster_internal" and (parsed.scheme not in {"http", "https"}
            or not parsed.hostname.endswith((".svc", ".svc.cluster.local"))):
        raise ValueError("Cluster Model Provider requires Service DNS")
    return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80), parsed.path, scope
