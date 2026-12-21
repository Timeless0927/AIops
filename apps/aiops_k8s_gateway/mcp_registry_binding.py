"""Registry-owned snapshot, frozen binding and bound invocation capability.

Internal implementation of MCPRegistry's existing public Interface. The registry
assembles database, audit, credential and invocation-recording dependencies on
that same instance; this capability owns no second store or authorization path.
"""
from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib import error, request

from apps.internal_auth import internal_auth_headers
from apps.service_http import read_bounded_json

from .mcp_capabilities import (
    MCPRegistryError,
    capability_denial as _capability_denial,
)
from .mcp_scope_proof import endpoint_digest
from .registry_scopes import entries_cover_runtime_in
from .mcp_registry_read import _RegistryReads
from .tool_provider_policy import observation_source
from aiops.contracts.observability_source import canonical_json, digest, sha


JSON = dict[str, object]
ToolSender = Callable[..., JSON]
S3_CAPABILITIES = frozenset({'query_metrics', 'query_logs'})


class _RegistryBindings(_RegistryReads):
    """Complete binding capability on the Registry's single assembled instance."""

    def observation_material_in(self, conn, frozen, *, capability, target, now):
        if type(frozen) is not dict or capability not in S3_CAPABILITIES:
            raise MCPRegistryError('integration_unavailable', 'Frozen source unavailable')
        observations = {}
        for revision, binding in frozen.items():
            name = revision.partition('@')[0] if isinstance(revision, str) else None
            if name not in S3_CAPABILITIES:
                continue
            if observation_source(revision) is None or name in observations:
                raise MCPRegistryError('integration_unavailable', 'Frozen source unavailable')
            observations[name] = binding
        bound = observations.get(capability)
        if bound is None:
            raise MCPRegistryError('integration_unavailable', 'Frozen source unavailable')
        current = _raw_bindings_in(conn, target)
        denial = self.binding_denial_in(conn,bound,target=target)
        if denial is not None:
            raise MCPRegistryError('integration_unavailable' if denial=='verification_changed' else denial,
                                   'Frozen source unavailable')
        if bound != current.get(capability):
            raise MCPRegistryError('integration_changed', 'Frozen source changed')
        names = ('query_metrics','query_logs') if capability == 'query_logs' else ('query_metrics',)
        if any(n not in current or self._binding_identity_denial_in(conn,current[n],target=target) for n in names):
            raise MCPRegistryError('integration_unavailable', 'Frozen source unavailable')
        return {n:current[n] for n in names}, None


    def provider_bindings_in(self, conn: sqlite3.Connection, *, target: object, source_check=None,
                             purpose="read", request_id=None, context_digest=None, now=None,
                             actor_id="system:mcp-registry") -> JSON:
        """Resolve available, uniquely owned capabilities in the caller's transaction."""
        result = {}
        for name, candidates in _provider_candidates_in(conn, target).items():
            if name in S3_CAPABILITIES and len(candidates) != 1:
                for row, _, _ in candidates:
                    self._audit(conn, actor_id=actor_id, integration_id=row['id'],
                        action='mcp_integration_source_denied', reason='integration_scope_unverified', before=None,
                        after={'capability': name, 'source_reason': 'ambiguous_capability_owner'},
                        result='rejected', request_id=request_id or 'source-check-missing')
        for name, binding in _raw_bindings_in(conn, target).items():
            if name not in S3_CAPABILITIES or self.binding_denial_in(conn, binding, target=target,
                    source_check=source_check.get(name) if isinstance(source_check, dict) else None,
                    purpose=purpose, request_id=request_id, context_digest=context_digest, now=now,
                    actor_id=actor_id) is None:
                result[name] = binding
        return result

    def binding_denial_in(self, conn: sqlite3.Connection, binding: object, *, target: object,
                          source_check=None, purpose="read", request_id=None, context_digest=None,
                          now=None, actor_id="system:mcp-registry") -> str | None:
        """Revalidate every frozen identity; never switch owner or observation."""
        return self.accepted_binding_denial_in(conn, binding=binding, target=target)

    @staticmethod
    def accepted_binding_denial_in(conn, *, binding, target):
        """Current local Registry identity for an already accepted observation.

        This is a read, never a new source permit, resolution or audit write.
        """
        denial = _RegistryBindings._binding_identity_denial_in(conn, binding, target=target)
        if denial is None and binding.get('capability') in S3_CAPABILITIES:
            if binding != _raw_bindings_in(conn, target).get(binding['capability']):
                return 'integration_changed'
        return denial

    @staticmethod
    def _binding_identity_denial_in(conn, binding, *, target):
        if (not isinstance(binding, dict) or any(not isinstance(binding.get(key), str) or not binding[key]
                for key in ("integration_id", "integration_revision"))):
            return "integration_changed"
        row = conn.execute("SELECT * FROM mcp_integrations WHERE id = ?", (binding.get("integration_id"),)).fetchone()
        if row is None or row["revision"] != binding.get("integration_revision"):
            return "integration_changed"
        if row["current_verification_id"] is None:
            prior = conn.execute("SELECT 1 FROM mcp_verifications WHERE id = ? AND integration_id = ?",
                                 (binding.get("verification_id"), row["id"])).fetchone()
            return "verification_changed" if prior is not None else "integration_unavailable"
        verification = conn.execute("SELECT * FROM mcp_verifications WHERE id = ?",
                                    (row["current_verification_id"],)).fetchone()
        if (verification is None or verification["id"] != binding.get("verification_id")
                or verification["digest"] != binding.get("verification_digest")
                or verification["integration_id"] != row["id"]
                or verification["integration_revision"] != row["revision"]):
            return "verification_changed"
        if any(not isinstance(binding.get(key), str) or not binding[key]
               for key in ("capability", "capability_version")):
            return "integration_unavailable"
        candidates = _provider_candidates_in(conn, target).get(binding.get("capability"), [])
        if (len(candidates) != 1 or candidates[0][0]["id"] != row["id"]
                or candidates[0][2]["version"] != binding.get("capability_version")):
            return "integration_unavailable"
        return None

    def invoke_bound(self, binding: object, arguments: object, *, target: object, actor_id: str,
                     request_id: str, timeout: float = 5, send: ToolSender | None = None,
                     source_check=None, context_digest=None) -> JSON:
        """Authorize/audit briefly, then send using the immutable bound observation."""
        if (not isinstance(arguments, dict) or not isinstance(timeout, (int, float))
                or isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 < timeout <= 12):
            raise MCPRegistryError("invalid_request", "Invalid MCP arguments or timeout")
        binding = dict(binding) if isinstance(binding, dict) else {}
        details = {key: binding.get(key) for key in ("capability", "capability_version", "integration_id",
                   "integration_revision", "verification_id", "verification_digest")}
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            denial = (self.binding_denial_in(conn, binding, target=target, source_check=source_check,
                purpose='read', request_id=request_id, context_digest=context_digest,
                now=self._source_now(), actor_id=actor_id) if binding.get('capability') in S3_CAPABILITIES else
                self.binding_denial_in(conn, binding, target=target))
            if binding.get('capability') in S3_CAPABILITIES:
                # O4/O5 must supply the read/route boundary. An ordinary sender,
                # even with a valid grant_issue permit, cannot open that path.
                denial = denial or 'integration_unavailable'
                details.update(gap='integration_scope_unverified', source_reason='read_route_unavailable')
            self._audit(conn, actor_id=actor_id, integration_id=str(binding.get("integration_id", "")),
                        action="mcp_integration_invoke_denied" if denial else "mcp_integration_invoke_authorized",
                        reason=denial or "bound_tool_invocation", before=None, after=details,
                        result="rejected" if denial else "success", request_id=request_id)
            if denial is None:
                row = self._get_in(conn, str(binding["integration_id"]))
                verification = conn.execute("SELECT observed_json FROM mcp_verifications WHERE id = ?",
                                            (binding["verification_id"],)).fetchone()
                capability = next(item for item in json.loads(verification["observed_json"])
                                  if item["name"] == binding["capability"] and item["version"] == binding["capability_version"])
            conn.commit()
        if denial is not None:
            raise MCPRegistryError(denial, "MCP binding is not authorized")
        source = {"provider_kind": "mcp", "ref": binding["integration_id"],
                  **{key: binding[key] for key in ("integration_revision", "verification_id", "verification_digest")}}
        try:
            result = (send or _send_tool)(str(row["endpoint"]), str(capability["path"]), self._decrypt(row),
                                         dict(arguments), request_id, timeout=timeout)
            if not isinstance(result, dict):
                raise ValueError("invalid MCP response")
        except Exception as exc:
            self._record_invoke(row, str(binding["capability"]), actor_id=actor_id, request_id=request_id,
                                result="failed", binding=details)
            raise MCPRegistryError("integration_unavailable", "MCP Integration call failed") from exc
        self._record_invoke(row, str(binding["capability"]), actor_id=actor_id, request_id=request_id,
                            result="success", binding=details)
        return {"result": result, "source": source}

    def _source_now(self):
        return datetime.fromtimestamp(self._clock(), timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')

    def authorized_snapshot(self, scope: object, *, actor_id: str, request_id: str,
                            context_digest: str | None = None, deadline: float | None = None) -> JSON:
        started = self._source_monotonic()
        deadline = started + 12 if deadline is None else deadline
        if type(deadline) not in (int,float) or not math.isfinite(deadline) or not started < deadline <= started+12:
            raise MCPRegistryError('integration_unavailable', 'Grant preparation expired')
        if context_digest is not None:
            sha(context_digest)
        with self._database.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            result = {}
            for name,binding in _raw_bindings_in(conn,scope).items():
                if self.binding_denial_in(conn,binding,target=scope):
                    continue
                result[name] = {**binding,'name':name,'version':binding['capability_version'],
                                'enabled':True,'read_only':True,'mutation':False}
                self._audit(conn,actor_id=actor_id,integration_id=binding['integration_id'],
                    action='mcp_integration_use',reason='authorized_snapshot',before=None,
                    after={'capability':name},result='success',request_id=request_id)
            if self._source_monotonic() >= deadline:
                raise MCPRegistryError('integration_unavailable', 'Grant preparation expired')
            conn.commit()
            return result


def _provider_candidates_in(conn: sqlite3.Connection, target: object) -> dict[str, list[tuple[sqlite3.Row, sqlite3.Row, JSON]]]:
    candidates: dict[str, list[tuple[sqlite3.Row, sqlite3.Row, JSON]]] = {}
    for row, verification, observed in _generic_observations_in(conn, target):
        for capability in observed:
            candidates.setdefault(str(capability["name"]), []).append((row, verification, capability))
    return candidates


def _source_identity(binding):
    return dict(binding)


def _raw_bindings_in(conn, target):
    bindings = {}
    for name, values in _provider_candidates_in(conn, target).items():
        if len(values) != 1:
            continue
        row, verification, capability = values[0]
        binding = {'capability': name, 'capability_version': capability['version'],
                   'integration_id': row['id'], 'integration_revision': row['revision'],
                   'verification_id': verification['id'], 'verification_digest': verification['digest']}
        if name in S3_CAPABILITIES:
            # A verification containing old proof material is historical only.
            if verification['observability_scope_proof_json'] is not None:
                continue
            binding.update(mcp_endpoint_digest=endpoint_digest(row['endpoint']),
                           mcp_method='POST',mcp_path=capability['path'],ownership_source=None)
        bindings[name] = binding
    if 'query_logs' in bindings:
        if 'query_metrics' not in bindings:
            del bindings['query_logs']
        else:
            bindings['query_logs']['ownership_source'] = _source_identity(bindings['query_metrics'])
    return bindings


def _generic_observations_in(
    conn: sqlite3.Connection, target: object,
) -> Iterator[tuple[sqlite3.Row, sqlite3.Row, list[JSON]]]:
    """Visible verified generic observations shared by binding selection and denial audit."""
    if not isinstance(target, dict) or set(target) != {"resource_type", "identity"}:
        return
    for row in conn.execute("SELECT * FROM mcp_integrations ORDER BY created_at, id").fetchall():
        if (not row["enabled"] or row["verification_state"] != "verified"
                or row["verified_revision"] != row["revision"] or row["health_status"] != "ok"):
            continue
        verification = conn.execute("SELECT * FROM mcp_verifications WHERE id = ?",
                                    (row["current_verification_id"],)).fetchone()
        if (verification is None or verification["integration_id"] != row["id"]
                or verification["integration_revision"] != row["revision"]):
            continue
        observed = json.loads(verification["observed_json"])
        if (_capability_denial(json.loads(row["capabilities_json"]), observed) is not None
                or not entries_cover_runtime_in(conn, json.loads(row["allowed_scope_json"]), target)):
            continue
        yield row, verification, observed


def _send_tool(
    endpoint: str, path: str, credential: str | None, arguments: JSON, request_id: str, *, timeout: float = 5,
) -> JSON:
    body = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    headers = {
        "Accept": "application/json", "Content-Type": "application/json",
        "X-Request-ID": request_id, "X-Correlation-ID": request_id,
    }
    headers.update(
        {"Authorization": f"Bearer {credential}"}
        if credential is not None else internal_auth_headers()
    )
    outbound = request.Request(f"{endpoint}{path}", data=body, headers=headers, method="POST")
    try:
        with request.urlopen(outbound, timeout=timeout) as response:
            payload = read_bounded_json(response)
    except (OSError, TimeoutError, error.URLError, ValueError) as exc:
        raise MCPRegistryError("integration_unavailable", "MCP Integration call failed") from exc
    if not isinstance(payload, dict):
        raise MCPRegistryError("integration_unavailable", "MCP Integration response is invalid")
    return payload
