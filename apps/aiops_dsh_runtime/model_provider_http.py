"""Signed-role HTTP boundary and one-shot native verification/activation."""
from __future__ import annotations

from .lifecycle_budget import LifecyclePolicy
from .lifecycle_operations import LifecycleOperations

from aiops.contracts.dsh_model_provider import ModelProviderError, VerificationResult
from .model_provider import ModelProviderConfiguration
from .model_provider_targets import ApprovedModelTargets


_ROOT = "/internal/v1/model-provider"
_MANAGEMENT = {_ROOT, _ROOT + "/status", _ROOT + "/test"}


class ModelProviderHTTPAdapter:
    """No HTTP server, keys, threads or SDK ownership in this adapter."""

    def __init__(self, owner: ModelProviderConfiguration, *, management_guard, probe,
                 activate, deactivate, runtime_state, approved_targets: ApprovedModelTargets,
                 start_management_task, operations=None, policy=None):
        self.operations = operations or LifecycleOperations()
        self.policy = policy or LifecyclePolicy()
        self.owner, self._guard, self._probe = owner, management_guard, probe
        self._activate, self._deactivate = activate, deactivate
        self._runtime_state, self._targets = runtime_state, approved_targets
        self._start_task = start_management_task

    def dispatch(self, method: str, path: str, payload: dict | None, *, role: str):
        action = "test" if path.endswith("/test") else "save"
        with self.operations.scope(self.policy.management(action, self.operations.clock)):
            if method == "GET":
                return self._dispatch(method, path, payload, role=role)
            try:
                return self.operations.call(object(), "management-http",
                    lambda: self._dispatch(method, path, payload, role=role))
            except TimeoutError:
                return _error(503, "owner_unavailable", "Management outcome or resource ownership is unresolved")

    def _dispatch(self, method, path, payload, *, role):
        if path not in _MANAGEMENT:
            return None
        if role != "gateway":
            return _error(403, "forbidden_service_role", "Service role is not permitted")
        try:
            if method == "GET" and path == _ROOT:
                return 200, {"model_provider": self._project(self.owner.detail())}
            if method == "GET" and path == _ROOT + "/status":
                return 200, {"model": self._project(self.owner.public_status())}
            _validate_mutation(method, path, payload)
            if path.endswith("/test"):
                existing = self.owner.verification_operation(payload["operation_id"])
                if existing is not None:
                    if existing["revision"] != payload["expected_revision"]:
                        raise ModelProviderError("operation_conflict", "Operation ID is already used")
                    return 202, {"verification": existing}
            action = "save" if method == "PUT" else "delete" if method == "DELETE" else None
            replay = self.owner.mutation_replay(action, payload) if action is not None else False
            if replay:
                return 200, {"model_provider": self._project(self.owner.detail())}
            with self._guard() as configuration_write_guard:
                if action is not None:
                    if self.owner.preflight_mutation(action, payload):
                        return 200, {"model_provider": self._project(self.owner.detail())}
                    fields = {k: v for k, v in payload.items()
                              if k not in {"actor_id", "operation_id", "expected_revision"}}
                    if method == "PUT":
                        self._targets.require_allowed(fields["endpoint"].rstrip("/"), fields["endpoint_scope"])
                    if not callable(configuration_write_guard):
                        raise ModelProviderError("owner_unavailable", "Configuration write barrier is unavailable")
                    self.operations.check()
                    with configuration_write_guard():
                        self.operations.check()
                        if method == "PUT":
                            detail = self.owner.save(fields, actor_id=payload["actor_id"],
                                operation_id=payload["operation_id"], expected_revision=payload["expected_revision"])
                        else:
                            detail = self.owner.delete(expected_revision=payload["expected_revision"],
                                                       operation_id=payload["operation_id"])
                    return 200, {"model_provider": self._project(detail)}
                candidate = self.owner.provider_for_revision(payload["expected_revision"])
                self._targets.require_allowed(candidate.endpoint, candidate.endpoint_scope)
                operation = self.owner.start_verification(expected_revision=payload["expected_revision"],
                    actor_id=payload["actor_id"], operation_id=payload["operation_id"])
                if operation["state"] == "verifying":
                    try:
                        self._start_task(lambda: self._run_test(payload["operation_id"]))
                    except Exception:
                        self.owner.fail_verification(payload["operation_id"])
                        raise
                return 202, {"verification": operation}
        except ModelProviderError as exc:
            return _error(_status(exc.code), exc.code, exc.message)
        except (TypeError, ValueError, KeyError):
            return _error(400, "invalid_request", "Invalid Model Provider request")
        except Exception as exc:
            code = getattr(exc, "code", "owner_unavailable")
            if code == "runtime_busy":
                return _error(409, code, "Runtime is busy")
            return _error(503, "owner_unavailable", "Model Provider owner is unavailable")

    def _run_test(self, operation_id):
        try:
            self._deactivate()
            self.owner.run_verification_once(self._verify_activate, operation_id=operation_id, reclaim=False)
        except Exception:
            with self.operations.scope(self.operations.cleanup_deadline(self.policy.cleanup_seconds), cleanup=True):
                self.owner.fail_verification(operation_id)

    def _verify_activate(self, revision, nonce):
        try:
            self.operations.check()
            self._targets.require_allowed(revision.endpoint, revision.endpoint_scope)
            result = self._probe(revision, nonce)
            if not isinstance(result, VerificationResult):
                raise ValueError("Invalid probe result")
            self.operations.check()
            if result.ok:
                if revision.image_input_supported and not result.image_input_supported:
                    return VerificationResult.failed("invalid_response")
                self._targets.require_allowed(revision.endpoint, revision.endpoint_scope)
                self._activate(revision)
            else:
                self._deactivate()
            return result
        except Exception:
            try:
                self._deactivate()
            except Exception:
                pass
            return VerificationResult.failed("provider_unavailable")


    def _project(self, value):
        state = self._runtime_state()
        active, epoch = state["active_model_revision"], state["runtime_epoch"]
        revision = value["configuration_revision"]
        if revision is None:
            runtime_state = "unconfigured"
        elif value["verification"]["state"] == "verifying":
            runtime_state = "activating"
        elif value["readiness"] == "ready" and active == revision:
            runtime_state = "ready"
        elif value["verification"]["state"] in {"unverified", "stale"}:
            runtime_state = "unverified"
        else:
            runtime_state = "unavailable"
        return {**value, "readiness": "ready" if runtime_state == "ready" else "not_ready",
                "runtime": {"state": runtime_state, "active_model_revision": active, "runtime_epoch": epoch}}


def _validate_mutation(method, path, payload):
    if (method, path) not in {("PUT", _ROOT), ("DELETE", _ROOT), ("POST", _ROOT + "/test")}:
        raise ModelProviderError("invalid_request", "Invalid Model Provider method")
    required = {"actor_id", "operation_id", "expected_revision"}
    if method == "PUT":
        required |= {"endpoint", "endpoint_scope", "model", "timeout_seconds", "api_key"}
    allowed = required | ({"image_input_supported", "context_window_tokens", "max_output_tokens"} if method == "PUT" else set())
    if (not isinstance(payload, dict) or not required <= payload.keys() or payload.keys() - allowed
            or not _text(payload["actor_id"]) or not _text(payload["operation_id"])
            or not (payload["expected_revision"] is None and method == "PUT"
                    or _text(payload["expected_revision"]))):
        raise ModelProviderError("invalid_request", "Invalid Model Provider fields")


def _text(value):
    return isinstance(value, str) and 0 < len(value.strip()) <= 200


def _status(code):
    return (403 if code == "model_target_not_allowed" else
            404 if code == "revision_not_found" else
            409 if code in {"revision_conflict", "operation_conflict", "runtime_busy", "model_revision_mismatch"} else
            503 if code in {"not_configured", "provider_not_ready", "owner_unavailable"} else 400)


def _error(status, code, message):
    return status, {"error": {"code": code, "message": message}}
