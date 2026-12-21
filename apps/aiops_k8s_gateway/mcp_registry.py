"""Gateway-owned registry for administrator-governed MCP Integrations."""

from __future__ import annotations

import base64
import json
import math
import os
import sqlite3
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from datetime import datetime, timedelta
from urllib import error, request

from aiops.security.secure_input import (
    decrypt_secure_input_refs,
    encrypt_secure_input,
    read_change_encryption_key,
    secure_input_placeholder,
)
from apps.internal_auth import internal_auth_headers
from apps.service_http import read_bounded_json

from .gateway_audit import insert_admin_audit
from .gateway_db import GatewayDatabase
from .mcp_scope_proof import observation_digest
from .mcp_registry_binding import _RegistryBindings
from aiops.contracts.observability_source import canonical_json, digest, sha
from .observability_read_authority import ObservabilityReadAuthority
from .mcp_capabilities import (
    MCPRegistryError,
    normalize_configuration as _configuration,
    observe_health as _health,
    capability_denial as _capability_denial,
)
from . import mcp_registry_schema, scope_migration_schema, mcp_verification_schema  # noqa: F401
from .registry_scopes import RegistryScopeError, normalize_scopes_in


JSON = dict[str, object]
Probe = Callable[[str, str | None, str], JSON]


class MCPRegistry(_RegistryBindings):
    """Owns exact MCP configuration, verification, scope and use decisions."""

    def __init__(
        self,
        database: GatewayDatabase | Path | str,
        *,
        key_path: Path | str | None = None,
        clock: Callable[[], float] = time.time,
        id_factory: Callable[[], str] | None = None,
        revision_id: Callable[[], str] | None = None,
        nonce_source: Callable[[int], bytes] = os.urandom,
        verification_id: Callable[[], str] | None = None,
        read_authority=None,
        read_transport=None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._database = database if isinstance(database, GatewayDatabase) else GatewayDatabase(database)
        self._key_path = Path(key_path or os.getenv("AIOPS_MCP_ENCRYPTION_KEY_PATH", "/var/run/secrets/aiops-mcp/key"))
        self._clock = clock
        self._id_factory = id_factory or (lambda: f"mcp-{uuid.uuid4().hex}")
        self._revision_id = revision_id or (lambda: f"mcp-revision:{uuid.uuid4().hex}")
        self._nonce_source = nonce_source
        self._verification_id = verification_id or (lambda: f"mcp-verification:{uuid.uuid4().hex}")
        self._read_authority = read_authority
        self._read_transport = read_transport
        self._source_monotonic = monotonic

    @property
    def database(self) -> GatewayDatabase:
        return self._database

    @property
    def read_authority(self):
        return self._read_authority

    def prepare_read(self, *, capability, bindings, target, spec, actor_id, request_id,
                     context_digest, deadline):
        started = self._source_monotonic()
        if (type(self._read_authority) is not ObservabilityReadAuthority or self._read_transport is None or
                type(deadline) not in (int,float) or not math.isfinite(deadline) or not started < deadline <= started+12):
            raise MCPRegistryError('integration_unavailable', 'Read assembly unavailable')
        sha(context_digest)
        frozen = json.loads(canonical_json(bindings))
        names = {'query_metrics','query_logs'} if capability == 'query_logs' else {'query_metrics'}
        if capability not in names or type(frozen) is not dict or set(frozen) != names:
            raise MCPRegistryError('integration_unavailable', 'Read binding unavailable')
        with self._database.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            for name,binding in frozen.items():
                if self.binding_denial_in(conn,binding,target=target):
                    raise MCPRegistryError('integration_changed', 'Read binding changed')
                try:
                    self._read_authority.profile(binding)
                except ValueError as exc:
                    raise MCPRegistryError('integration_unavailable','Read profile unavailable') from exc
            self._audit(conn,actor_id=actor_id,integration_id=frozen[capability]['integration_id'],
                action='mcp_integration_read_prepared',reason='read',before=None,
                after={'capability':capability,'spec_digest':digest(spec)},result='success',request_id=request_id)
            if self._source_monotonic() >= deadline:
                raise MCPRegistryError('integration_unavailable', 'Read preparation expired')
            conn.commit()
        return dict(bindings=frozen, spec=json.loads(canonical_json(spec)), target=json.loads(canonical_json(target)),
                    request_id=request_id, context_digest=context_digest, capability=capability)

    def registration_denial_in(self, conn: sqlite3.Connection, *, capability: str,
                               capability_version: str, risk: str) -> str | None:
        """Check admission against an owner-held exact verification, without I/O."""
        for row in conn.execute("SELECT * FROM mcp_integrations WHERE verification_state='verified'"):
            if row["verified_revision"] != row["revision"]:
                continue
            verification = conn.execute("SELECT * FROM mcp_verifications WHERE id=?",
                                        (row["current_verification_id"],)).fetchone()
            if (verification is None or verification["integration_id"] != row["id"]
                    or verification["integration_revision"] != row["revision"]):
                continue
            observed = json.loads(verification["observed_json"])
            if _capability_denial(json.loads(row["capabilities_json"]), observed):
                continue
            if any(item["name"] == capability and item["version"] == capability_version
                   and item["read_only"] is (risk == "read")
                   and item["mutation"] is (risk == "mutate") for item in observed):
                return None
        return "invalid_provider"

    def list(self) -> list[JSON]:
        with self._database.connect() as conn:
            rows = conn.execute("SELECT * FROM mcp_integrations ORDER BY created_at, id").fetchall()
        return [_project(row) for row in rows]

    def get(self, integration_id: str) -> JSON:
        with self._database.connect() as conn:
            return _project(self._get_in(conn, integration_id))

    def create(
        self,
        *,
        name: object,
        endpoint: object,
        credential: object,
        capabilities: object,
        scopes: object,
        enabled: object,
        actor_id: str,
        reason: str,
        request_id: str,
    ) -> JSON:
        values = _configuration(name, endpoint, capabilities, enabled)
        reason = _text(reason, "reason", 1_000)
        integration_id = self._id_factory()
        revision = self._revision_id()
        encrypted = self._encrypt(integration_id, credential)
        now = self._clock()
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            values["scopes"] = _normalize(
                conn, scopes=scopes, actor_id=actor_id, integration_id=integration_id,
                action="mcp_integration_create_denied", reason=reason, request_id=request_id)
            try:
                conn.execute(
                    """
                    INSERT INTO mcp_integrations (
                        id, name, endpoint, credential_nonce, credential_ciphertext,
                        credential_sha256, credential_key_fingerprint, capabilities_json,
                        allowed_scope_json, enabled, revision, verification_state,
                        verification_reason, health_status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unverified',
                              'verification_required', 'unknown', ?, ?)
                    """,
                    (
                        integration_id, values["name"], values["endpoint"], *encrypted,
                        _json(values["capabilities"]), _json(values["scopes"]),
                        int(values["enabled"]), revision, now, now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise MCPRegistryError("integration_conflict", "MCP Integration already exists") from exc
            after = _project(self._get_in(conn, integration_id))
            self._audit(
                conn, actor_id=actor_id, integration_id=integration_id,
                action="mcp_integration_create", reason=reason, before=None,
                after=after, result="success", request_id=request_id,
            )
            conn.commit()
        return after

    def update(
        self,
        integration_id: str,
        *,
        name: object,
        endpoint: object,
        credential: object,
        capabilities: object,
        scopes: object,
        enabled: object,
        expected_revision: object,
        actor_id: str,
        reason: str,
        request_id: str,
    ) -> JSON:
        values = _configuration(name, endpoint, capabilities, enabled)
        reason = _text(reason, "reason", 1_000)
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._get_in(conn, integration_id)
            if expected_revision != row["revision"]:
                raise MCPRegistryError("revision_conflict", "MCP Integration revision changed")
            values["scopes"] = _normalize(
                conn, scopes=scopes, actor_id=actor_id, integration_id=integration_id, reason=reason, request_id=request_id)
            encrypted = (
                (row["credential_nonce"], row["credential_ciphertext"], row["credential_sha256"], row["credential_key_fingerprint"])
                if credential is None else self._encrypt(integration_id, credential)
            )
            before = _project(row)
            conn.execute(
                """
                UPDATE mcp_integrations
                SET name = ?, endpoint = ?, credential_nonce = ?, credential_ciphertext = ?,
                    credential_sha256 = ?, credential_key_fingerprint = ?, capabilities_json = ?,
                    allowed_scope_json = ?, enabled = ?, revision = ?, verification_state = 'unverified',
                    verification_reason = 'verification_required', verified_revision = NULL, current_verification_id = NULL,
                    capability_snapshot_json = NULL, health_status = 'unknown', health_error = NULL,
                    health_checked_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (
                    values["name"], values["endpoint"], *encrypted,
                    _json(values["capabilities"]), _json(values["scopes"]),
                    int(values["enabled"]), self._revision_id(), self._clock(), integration_id,
                ),
            )
            after = _project(self._get_in(conn, integration_id))
            action = (
                f"mcp_integration_{'enable' if after['enabled'] else 'disable'}"
                if before["enabled"] != after["enabled"] else "mcp_integration_update"
            )
            self._audit(
                conn, actor_id=actor_id, integration_id=integration_id, action=action,
                reason=reason, before=before, after=after, result="success", request_id=request_id,
            )
            conn.commit()
        return after

    def verify(
        self,
        integration_id: str,
        *,
        actor_id: str,
        reason: str,
        request_id: str,
        probe: Probe | None = None,
    ) -> JSON:
        reason = _text(reason, "reason", 1_000)
        with self._database.connect() as conn:
            row = self._get_in(conn, integration_id)
            before = _project(row)
        health_status = "unavailable"
        health_error: str | None = "integration_unavailable"
        observed: list[JSON] | None = None
        scope_proof: JSON | None = None
        verification_state = "failed"
        verification_reason = "health_unavailable"
        try:
            credential = self._decrypt(row)
            response = (probe or _probe)(str(row["endpoint"]), credential, request_id)
            health_status, health_error, observed = _health(response)
            if health_status == "ok":
                verification_reason = _capability_denial(json.loads(str(row["capabilities_json"])), observed)
                verification_state = "verified" if verification_reason is None else "failed"
        except Exception:
            # Never persist provider exceptions: their text may include credentials or response bodies.
            pass
        now = self._clock()
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._get_in(conn, integration_id)
            if current["revision"] != row["revision"]:
                raise MCPRegistryError("revision_conflict", "MCP Integration revision changed during verification")
            verification_id = None
            if verification_state == "verified":
                canonical = _json(observed)
                digest = observation_digest(observed, scope_proof)
                canonical_proof = _json(scope_proof) if scope_proof is not None else None
                previous = conn.execute("SELECT * FROM mcp_verifications WHERE id = ?",
                                        (current["current_verification_id"],)).fetchone()
                if (previous is not None and previous["integration_id"] == integration_id
                        and previous["integration_revision"] == current["revision"]
                        and previous["digest"] == digest
                        and previous["observability_scope_proof_json"] == canonical_proof):
                    verification_id = previous["id"]
                else:
                    verification_id = self._verification_id()
                    conn.execute(
                        """INSERT INTO mcp_verifications
                           (id, integration_id, integration_revision, observed_json, digest,
                            verified_by, verified_at, observability_scope_proof_json)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (verification_id, integration_id, current["revision"], canonical, digest,
                         actor_id, now, canonical_proof),
                    )
            conn.execute(
                """
                UPDATE mcp_integrations
                SET current_verification_id = ?, verification_state = ?, verification_reason = ?, verified_revision = ?,
                    capability_snapshot_json = ?,
                    verified_snapshot_json = CASE WHEN ? = 'verified' THEN ? ELSE verified_snapshot_json END,
                    health_status = ?, health_error = ?, health_checked_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    verification_id, verification_state, verification_reason,
                    str(row["revision"]) if verification_state == "verified" else None,
                    _json(observed) if observed is not None else None,
                    verification_state, _json(observed) if observed is not None else None,
                    health_status, health_error, now, now, integration_id,
                ),
            )
            after = _project(self._get_in(conn, integration_id))
            self._audit(
                conn, actor_id=actor_id, integration_id=integration_id,
                action="mcp_integration_verify", reason=reason, before=before,
                after={**after, "verification_id": verification_id,
                       "verification_digest": digest if verification_id is not None else None,
                       **({"observability_scope_proof": scope_proof} if scope_proof is not None else {})},
                result="success" if verification_state == "verified" else "rejected",
                request_id=request_id,
            )
            conn.commit()
        return after


    def _record_invoke(
        self,
        row: sqlite3.Row,
        tool: str,
        *,
        actor_id: str,
        request_id: str,
        result: str,
        binding: JSON | None = None,
    ) -> None:
        with self._database.connect() as conn:
            self._audit(
                conn, actor_id=actor_id, integration_id=str(row["id"]),
                action="mcp_integration_invoke", reason="tool_invocation",
                before=None, after=binding or {"capability": tool}, result=result, request_id=request_id,
            )
            conn.commit()

    def _encrypt(self, integration_id: str, credential: object) -> tuple[bytes | None, bytes | None, str | None, str | None]:
        if credential is None:
            return None, None, None, None
        value = _text(credential, "credential", 8_000)
        key = read_change_encryption_key(self._key_path)
        nonce = self._nonce_source(12)
        if len(nonce) != 12:
            raise MCPRegistryError("encryption_failed", "MCP credential nonce is invalid")
        ciphertext, digest, fingerprint = encrypt_secure_input(
            input_id=integration_id, key_name="mcp_credential", value=value, key=key, nonce=nonce,
        )
        return nonce, ciphertext, digest, fingerprint

    def _decrypt(self, row: sqlite3.Row) -> str | None:
        if row["credential_ciphertext"] is None:
            return None
        placeholder = secure_input_placeholder(str(row["id"]))
        refs = [{
            "id": str(row["id"]), "key_name": "mcp_credential", "placeholder": placeholder,
            "sha256": str(row["credential_sha256"]),
            "key_fingerprint": str(row["credential_key_fingerprint"]),
            "nonce": base64.urlsafe_b64encode(bytes(row["credential_nonce"])).decode(),
            "ciphertext": base64.urlsafe_b64encode(bytes(row["credential_ciphertext"])).decode(),
        }]
        return decrypt_secure_input_refs(refs, key_path=self._key_path)[placeholder]

    @staticmethod
    def _get_in(conn: sqlite3.Connection, integration_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM mcp_integrations WHERE id = ?", (integration_id,)).fetchone()
        if row is None:
            raise MCPRegistryError("integration_not_found", "MCP Integration not found")
        return row

    @staticmethod
    def _audit(
        conn: sqlite3.Connection,
        *,
        actor_id: str,
        integration_id: str,
        action: str,
        reason: str,
        before: JSON | None,
        after: JSON | None,
        result: str,
        request_id: str,
    ) -> None:
        insert_admin_audit(
            conn, actor_id=actor_id, target_type="mcp_integration", target_id=integration_id,
            action=action, reason=reason, before=before, after=after, result=result,
            request_id=request_id,
        )


def _project(row: sqlite3.Row) -> JSON:
    snapshot = json.loads(str(row["capability_snapshot_json"])) if row["capability_snapshot_json"] else None
    verified = json.loads(str(row["verified_snapshot_json"])) if row["verified_snapshot_json"] else None
    return {
        "id": str(row["id"]), "name": str(row["name"]), "endpoint": str(row["endpoint"]),
        "credential_configured": row["credential_ciphertext"] is not None,
        "capabilities": json.loads(str(row["capabilities_json"])),
        "scopes": json.loads(str(row["allowed_scope_json"])),
        "enabled": bool(row["enabled"]), "revision": str(row["revision"]),
        "verification": {
            "state": str(row["verification_state"]), "reason_code": row["verification_reason"],
            "verified_revision": row["verified_revision"],
        },
        "health": {
            "status": str(row["health_status"]), "checked_at": row["health_checked_at"],
            "error": row["health_error"],
        },
        "capability_snapshot": snapshot, "verified_capability_snapshot": verified,
        "capability_changed": snapshot is not None and verified is not None and snapshot != verified,
        "created_at": float(row["created_at"]), "updated_at": float(row["updated_at"]),
    }


def _probe(endpoint: str, credential: str | None, request_id: str) -> JSON:
    headers = {"Accept": "application/json", "X-Request-ID": request_id}
    if credential is not None:
        headers["Authorization"] = f"Bearer {credential}"
    outbound = request.Request(f"{endpoint}/healthz", headers=headers, method="GET")
    try:
        with request.urlopen(outbound, timeout=3) as response:
            payload = read_bounded_json(response)
    except (OSError, TimeoutError, error.URLError, ValueError) as exc:
        raise MCPRegistryError("integration_unavailable", "MCP Integration is unavailable") from exc
    if not isinstance(payload, dict):
        raise MCPRegistryError("integration_unavailable", "MCP Integration health response is invalid")
    return payload


def _text(value: object, field: str, maximum: int) -> str:
    normalized = value.strip() if isinstance(value, str) else ""
    if not normalized or len(normalized) > maximum:
        raise MCPRegistryError("invalid_request", f"{field} is required")
    return normalized


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _normalize(conn, *, actor_id, integration_id, reason, request_id, action="mcp_integration_update_denied", **values):
    try:
        return normalize_scopes_in(conn, **values)
    except RegistryScopeError as exc:
        MCPRegistry._audit(conn, actor_id=actor_id, integration_id=integration_id,
                           action=action, reason=reason, before=None,
                           after={"denial": exc.code}, result="rejected", request_id=request_id)
        conn.commit()
        raise MCPRegistryError(exc.code, str(exc)) from exc
