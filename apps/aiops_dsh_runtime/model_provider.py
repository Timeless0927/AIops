"""Runtime-owned Model Provider configuration and readiness state."""

from __future__ import annotations
from .lifecycle_operations import LifecycleOperations
from .lifecycle_budget import DeadlineExpired

import hashlib
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from .model_provider_crypto import CredentialCipher
from .model_provider_repository import ModelProviderRepository, RepositoryConflict


from aiops.contracts.dsh_model_provider import (
    DEFAULT_CONTEXT_WINDOW_TOKENS, DEFAULT_MAX_OUTPUT_TOKENS,
    ModelProviderError, ProviderRevision, VerificationResult, bounded_reason_code, validate_token_limits,
)

JSON = dict[str, object]


class ModelProviderConfiguration:
    """Owns immutable provider revisions and exposes masked readiness projections."""

    def __init__(
        self,
        repository: ModelProviderRepository,
        cipher: CredentialCipher,
        *,
        clock: Callable[[], float],
        revision_id: Callable[[], str],
        verification_nonce: Callable[[], str],
        operations=None,
    ) -> None:
        self.operations = operations or LifecycleOperations()
        self.db_path = repository.db_path
        self._repository = repository
        self._cipher = cipher
        self._clock = clock
        self._revision_id = revision_id
        self._verification_nonce = verification_nonce

    def _external(self, phase, call):
        with self.operations.scope(self.operations.deadline(60)):
            return self.operations.call(self, phase, call)

    def save(
        self,
        payload: JSON,
        *,
        actor_id: str,
        expected_revision: str | None = None,
        operation_id: str | None = None,
    ) -> JSON:
        # The repository atomically requires expected_revision to be current.
        # Its immutable row also gives delayed replays the original defaults.
        inherited_limits = _limits_from_row(
            self._repository.revision(expected_revision) if expected_revision is not None else None
        )
        endpoint, endpoint_scope, model, timeout_seconds, api_key, image_input_supported, context_window_tokens, max_output_tokens = _validate_configuration(
            payload, inherited_limits=inherited_limits
        )
        mutation_hash = _hash(
            {
                "action": "save",
                "endpoint": endpoint,
                "endpoint_scope": endpoint_scope,
                "model": model,
                "timeout_seconds": timeout_seconds,
                "api_key": api_key,
                "image_input_supported": image_input_supported,
                **_nondefault_limits(context_window_tokens, max_output_tokens),
                "expected_revision": expected_revision,
            }
        )
        revision = self._external("revision-id", self._revision_id)
        now = self._external("provider-clock", self._clock)
        try:
            self.operations.check()
            self._repository.save_revision(
                {
                    "revision": revision,
                    "endpoint": endpoint,
                    "endpoint_scope": endpoint_scope,
                    "model": model,
                    "timeout_seconds": timeout_seconds,
                    "image_input_supported": image_input_supported,
                    "context_window_tokens": context_window_tokens,
                    "max_output_tokens": max_output_tokens,
                    "credential_ciphertext": self._external("credential-encrypt", lambda: self._cipher.encrypt(api_key)),
                    "actor_id": actor_id,
                    "created_at": now,
                },
                expected_revision=expected_revision,
                operation_id=operation_id,
                mutation_hash=mutation_hash,
            )
        except RepositoryConflict as exc:
            raise _repository_error(exc) from exc
        return self.detail()

    def detail(self) -> JSON:
        row, verification, availability, effective = self._repository.snapshot()
        if row is None:
            return {
                "readiness": "not_ready",
                "configuration_revision": None,
                "configuration": None,
                "verification": _unverified(None, "not_applicable"),
                "availability": {"state": "unavailable", "observed_at": None, "reason_code": "not_configured"},
            }
        revision = str(row["revision"])
        verification_view = _verification_view(verification, revision)
        availability_view = _availability_view(availability, revision, verification_view)
        ready = verification_view["state"] == "verified" and availability_view["state"] == "available"
        return {
            "readiness": "ready" if ready else "not_ready",
            "configuration_revision": revision,
            "configuration": {
                "endpoint": str(row["endpoint"]),
                "endpoint_scope": str(row["endpoint_scope"]),
                "model": str(row["model"]),
                "timeout_seconds": int(row["timeout_seconds"]),
                "context_window_tokens": int(row["context_window_tokens"]),
                "max_output_tokens": int(row["max_output_tokens"]),
                "credential_configured": True,
                **({"image_input_supported": True} if bool(row["image_input_supported"]) else {}),
            },
            "verification": verification_view,
            "availability": availability_view,
        }

    def start_verification(
        self,
        *,
        expected_revision: str,
        actor_id: str,
        operation_id: str,
    ) -> JSON:
        now = self._external("provider-clock", self._clock)
        try:
            existing_state = self._repository.start_verification(
                {
                    "operation_id": operation_id,
                    "revision": expected_revision,
                    "nonce": self._verification_nonce(),
                    "actor_id": actor_id,
                    "created_at": now,
                }
            )
        except RepositoryConflict as exc:
            raise _repository_error(exc) from exc
        if existing_state is not None:
            return {
                "operation_id": operation_id,
                "revision": expected_revision,
                "state": _public_verification_state(existing_state),
            }
        return {"operation_id": operation_id, "revision": expected_revision, "state": "verifying"}

    def delete(self, *, expected_revision: str, operation_id: str | None = None) -> JSON:
        mutation_hash = _hash({"action": "delete", "expected_revision": expected_revision})
        try:
            self.operations.check()
            self._repository.delete_current(
                expected_revision=expected_revision,
                operation_id=operation_id,
                mutation_hash=mutation_hash,
                now=self._clock(),
            )
        except RepositoryConflict as exc:
            raise _repository_error(exc) from exc
        return self.detail()

    def run_verification_once(
        self,
        probe: Callable[[ProviderRevision, str], VerificationResult],
        *,
        lease_seconds: float = 300.0,
        operation_id: str | None = None,
        reclaim: bool = True,
    ) -> bool:
        now = self._external("provider-clock", self._clock)
        row = self._repository.claim_verification(
            now=now,
            lease_until=now + max(1.0, lease_seconds),
            operation_id=operation_id, reclaim=reclaim,
        )
        if row is None:
            return False
        operation_id = str(row["operation_id"])
        try:
            provider_revision = self.provider_for_revision(str(row["revision"]))
            result = probe(provider_revision, str(row["nonce"]))
            if not isinstance(result, VerificationResult):
                raise TypeError("Model Provider probe must return VerificationResult")
            if result.ok and provider_revision.image_input_supported and not result.image_input_supported:
                result = VerificationResult.failed("invalid_response", latency_ms=result.latency_ms)
        except Exception:
            result = VerificationResult.failed("provider_unavailable")
        try:
            self.operations.check()
        except DeadlineExpired:
            result = VerificationResult.failed("provider_unavailable")
        with self.operations.scope(self.operations.cleanup_deadline(20), cleanup=True):
            checked_at = self._external("provider-clock", self._clock)
            state = "verified" if result.ok else "failed"
            reason = None if result.ok else bounded_reason_code(result.reason_code)
            availability_state = _availability_state(reason)
            self._repository.complete_verification(
                operation_id,
                {
                    "revision": str(row["revision"]),
                    "state": state,
                    "reason_code": reason,
                    "checked_at": checked_at,
                    "latency_ms": max(0, result.latency_ms),
                    "provider_summary": result.provider_summary[:200],
                    "availability_state": availability_state,
                },
            )
        return True

    def interrupt_verifications(self) -> None:
        """Call once at process startup before accepting any management request."""
        self._repository.interrupt_verifications(now=self._clock())

    def mutation_exists(self, operation_id: str) -> bool:
        """HTTP side effects run only after the first durable mutation commit."""
        return self._repository.mutation(operation_id) is not None

    def mutation_replay(self, action: str, payload: JSON) -> bool:
        """Validate a durable mutation before acquiring the runtime management slot.

        A matching replay is safe to answer while the native slot is busy. A reused
        operation ID with different input is an operation conflict and must fail
        before any SDK side effect is considered.
        """
        operation_id = payload.get("operation_id")
        if not isinstance(operation_id, str) or not operation_id:
            return False
        if action == "save":
            try:
                fields = {key: value for key, value in payload.items()
                          if key not in {"actor_id", "operation_id", "expected_revision"}}
                inherited_limits = _limits_from_row(
                    self._repository.revision(payload.get("expected_revision"))
                    if payload.get("expected_revision") is not None else None
                )
                (endpoint, endpoint_scope, model, timeout_seconds, api_key, image_input_supported,
                 context_window_tokens, max_output_tokens) = _validate_configuration(
                    fields, inherited_limits=inherited_limits
                )
            except (ModelProviderError, TypeError, ValueError) as exc:
                if isinstance(exc, ModelProviderError):
                    raise
                raise ModelProviderError("invalid_configuration", str(exc)) from exc
            mutation_hash = _hash({
                "action": "save",
                "endpoint": endpoint,
                "endpoint_scope": endpoint_scope,
                "model": model,
                "timeout_seconds": timeout_seconds,
                "api_key": api_key,
                "image_input_supported": image_input_supported,
                **_nondefault_limits(context_window_tokens, max_output_tokens),
                "expected_revision": payload.get("expected_revision"),
            })
        elif action == "delete":
            mutation_hash = _hash({"action": "delete", "expected_revision": payload.get("expected_revision")})
        else:
            raise ValueError("unsupported mutation action")
        row = self._repository.mutation(operation_id)
        if row is None:
            return False
        if str(row["action"]) != action or str(row["mutation_hash"]) != mutation_hash:
            raise ModelProviderError("operation_conflict", "operation_id is already used")
        return True

    def preflight_mutation(self, action: str, payload: JSON) -> bool:
        """Check a new write before resource I/O; the commit still requires CAS."""
        if self.mutation_replay(action, payload):
            return True
        if self.detail()["configuration_revision"] != payload.get("expected_revision"):
            raise ModelProviderError("revision_conflict", "Model Provider revision has changed")
        return False

    def verification_operation(self, operation_id: str) -> JSON | None:
        """Read a durable operation for idempotent HTTP acceptance without rerunning it."""
        row = self._repository.verification(operation_id)
        if row is None:
            return None
        return {"operation_id": row["operation_id"], "revision": row["revision"],
                "state": _public_verification_state(row["state"])}

    def fail_verification(self, operation_id: str) -> None:
        """A worker that could not start must never leave a queued phantom test."""
        self._repository.fail_verification(operation_id, now=self._external("provider-clock", self._clock))

    def provider_for_new_job(self) -> ProviderRevision:
        detail = self.detail()
        if detail["readiness"] != "ready":
            raise ModelProviderError("provider_not_ready", "Model Provider is not ready")
        return self.provider_for_revision(str(detail["configuration_revision"]))

    def provider_for_revision(self, revision: str) -> ProviderRevision:
        row = self._repository.revision(revision)
        if row is None:
            raise ModelProviderError("revision_not_found", "Model Provider revision was not found")
        return ProviderRevision(
            revision=str(row["revision"]),
            endpoint=str(row["endpoint"]),
            endpoint_scope=str(row["endpoint_scope"]),
            model=str(row["model"]),
            timeout_seconds=int(row["timeout_seconds"]),
            api_key=self._cipher.decrypt(str(row["credential_ciphertext"])),
            image_input_supported=bool(row["image_input_supported"]),
            context_window_tokens=int(row["context_window_tokens"]),
            max_output_tokens=int(row["max_output_tokens"]),
        )


    def reserve_input(self, deliveries, identity, before_seq, image_count):
        """Reserve the input and Provider admission sequence in their shared transaction."""
        deliveries.reserve(identity["native_id"], identity, before_seq, image_count, provider=self._repository)

    def record_input_result(self, deliveries, identity) -> bool:
        """Apply the original frozen aggregate without model I/O or releasing occupancy.

        This is also the recovery path after a failed apply: no new observation,
        reason, revision or child identity is synthesized from a read request.
        """
        with self._repository.delivery_transaction(deliveries.db_path) as transaction:
            proof = deliveries.frozen_observation(identity, transaction=transaction)
            reason = proof["provider_reason_code"]
            neutral = (proof['outcome'] == 'failed' and reason is None and proof['error_code'] in
                {'turn_budget_exhausted', 'step_budget_exhausted', 'budget_exhausted', 'session_budget_exhausted', 'grant_expired'})
            applied = self._repository.apply_observation(transaction, proof, None if neutral else {
                "revision": proof["model_revision"], "reason_code": reason,
                "availability_state": _availability_state(reason), "observed_at": self._clock(),
            })
            if applied and not proof["provider_applied"]:
                deliveries.mark_provider_applied(identity, transaction=transaction)
            return applied

    def public_status(self) -> JSON:
        detail = self.detail()
        return {
            "readiness": detail["readiness"],
            "configuration": "present" if detail["configuration_revision"] is not None else "absent",
            "configuration_revision": detail["configuration_revision"],
            "verification": detail["verification"],
            "availability": detail["availability"],
            **({"image_input_supported": True} if _supports_images(detail) else {}),
            **({"context_window_tokens": detail["configuration"]["context_window_tokens"]}
               if detail["readiness"] == "ready" else {}),
        }

def _unverified(revision: str | None, state: str) -> JSON:
    return {
        "operation_id": None,
        "state": state,
        "revision": revision,
        "checked_at": None,
        "reason_code": None if state == "not_applicable" else "test_required",
    }


def _verification_view(row: JSON | None, revision: str) -> JSON:
    if row is None:
        return _unverified(revision, "unverified")
    operation_id = str(row["operation_id"])
    row_revision = str(row["revision"])
    if row_revision != revision:
        return {
            "operation_id": operation_id,
            "state": "stale",
            "revision": row_revision,
            "checked_at": row["checked_at"],
            "reason_code": "configuration_changed",
        }
    state = _public_verification_state(str(row["state"]))
    return {
        "operation_id": operation_id,
        "state": state,
        "revision": row_revision,
        "checked_at": row["checked_at"],
        "reason_code": row["reason_code"],
    }


def _availability_view(row: JSON | None, revision: str, verification: JSON) -> JSON:
    if row is None:
        reason = "test_required" if verification["state"] != "stale" else "configuration_changed"
        return {"state": "unavailable", "observed_at": None, "reason_code": reason}
    if str(row["revision"]) != revision:
        return {"state": "unavailable", "observed_at": row["observed_at"], "reason_code": "configuration_changed"}
    return {
        "state": str(row["state"]),
        "observed_at": float(row["observed_at"]),
        "reason_code": row["reason_code"],
    }


def _public_verification_state(state: str) -> str:
    return "verifying" if state in {"queued", "running"} else state



def _availability_state(reason: str | None) -> str:
    if reason is None:
        return "available"
    if reason in {"rate_limited", "timeout"}:
        return "degraded"
    return "unavailable"


def _is_transient_reason(reason: str) -> bool:
    return reason in {"rate_limited", "timeout", "provider_unavailable"}


def _validate_configuration(
    payload: JSON,
    *,
    inherited_limits: tuple[int, int] | None = None,
) -> tuple[str, str, str, int, str, bool, int, int]:
    allowed = {"endpoint", "endpoint_scope", "model", "timeout_seconds", "api_key", "image_input_supported", "context_window_tokens", "max_output_tokens"}
    if set(payload) - allowed:
        raise ModelProviderError("invalid_configuration", "unsupported Model Provider field")
    endpoint = _text(payload, "endpoint", 2048).rstrip("/")
    endpoint_scope = str(payload.get("endpoint_scope") or "")
    parsed = urlparse(endpoint)
    if endpoint_scope not in {"external", "cluster_internal"}:
        raise ModelProviderError("invalid_configuration", "endpoint_scope must be external or cluster_internal")
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ModelProviderError("invalid_configuration", "invalid Model Provider endpoint")
    if endpoint_scope == "external" and parsed.scheme != "https":
        raise ModelProviderError("invalid_configuration", "external Model Provider endpoint must use HTTPS")
    if endpoint_scope == "cluster_internal" and (
        parsed.scheme not in {"http", "https"}
        or not (parsed.hostname.endswith(".svc") or parsed.hostname.endswith(".svc.cluster.local"))
    ):
        raise ModelProviderError("invalid_configuration", "cluster-internal endpoint must use Kubernetes service DNS")
    model = _text(payload, "model", 200)
    api_key = _text(payload, "api_key", 4096)
    image_input_supported = payload.get("image_input_supported", False)
    if not isinstance(image_input_supported, bool):
        raise ModelProviderError("invalid_configuration", "image_input_supported must be a boolean")
    timeout_seconds = payload.get("timeout_seconds")
    if not isinstance(timeout_seconds, int) or isinstance(timeout_seconds, bool) or not 5 <= timeout_seconds <= 120:
        raise ModelProviderError("invalid_configuration", "timeout_seconds must be an integer between 5 and 120")
    context_window_tokens = payload.get(
        "context_window_tokens",
        inherited_limits[0] if inherited_limits is not None else DEFAULT_CONTEXT_WINDOW_TOKENS,
    )
    max_output_tokens = payload.get(
        "max_output_tokens",
        inherited_limits[1] if inherited_limits is not None else DEFAULT_MAX_OUTPUT_TOKENS,
    )
    try:
        validate_token_limits(context_window_tokens, max_output_tokens)
    except ValueError as exc:
        raise ModelProviderError("invalid_configuration", str(exc)) from exc
    return endpoint, endpoint_scope, model, timeout_seconds, api_key, image_input_supported, context_window_tokens, max_output_tokens


def _limits_from_row(row: JSON | None) -> tuple[int, int] | None:
    if row is None:
        return None
    return int(row["context_window_tokens"]), int(row["max_output_tokens"])


def _nondefault_limits(context_window_tokens, max_output_tokens) -> JSON:
    # Canonical defaults keep durable pre-migration mutation replays valid.
    return {key: value for key, value, default in (
        ("context_window_tokens", context_window_tokens, DEFAULT_CONTEXT_WINDOW_TOKENS),
        ("max_output_tokens", max_output_tokens, DEFAULT_MAX_OUTPUT_TOKENS),
    ) if value != default}


def _supports_images(detail: JSON) -> bool:
    configuration = detail.get("configuration")
    verification = detail.get("verification")
    availability = detail.get("availability")
    return bool(
        isinstance(configuration, dict)
        and configuration.get("image_input_supported") is True
        and isinstance(verification, dict)
        and verification.get("state") == "verified"
        and isinstance(availability, dict)
        and availability.get("state") == "available"
    )


def _text(payload: JSON, field: str, maximum: int) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ModelProviderError("invalid_configuration", f"{field} is required")
    return value.strip()


def _hash(value: JSON) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _repository_error(error: RepositoryConflict) -> ModelProviderError:
    messages = {
        "not_configured": "Model Provider is not configured",
        "revision_conflict": "Model Provider revision has changed",
        "operation_conflict": "operation_id is already used",
    }
    return ModelProviderError(error.code, messages.get(error.code, "Model Provider persistence failed"))
