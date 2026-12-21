"""Single owner management side effects, service roles and durable idempotency."""
from contextlib import contextmanager

import pytest

from aiops.contracts.dsh_model_provider import ModelProviderError, VerificationResult
from apps.aiops_dsh_runtime.model_provider_http import ModelProviderHTTPAdapter
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from tests.model_provider_support import build_test_model_provider

ROOT = "/internal/v1/model-provider"
TARGET = {"endpoint": "https://models.example.test/v1", "endpoint_scope": "external", "protocol": "openai-completions"}


class Runtime:
    def __init__(self):
        self.busy = False
        self.active = None
        self.epoch = 0
        self.pending = None
        self.probes = []
        self.fail_start = False
        self.result = VerificationResult.succeeded(latency_ms=1, provider_summary="native nonce/tool verified")

    @contextmanager
    def guard(self):
        if self.busy:
            raise ModelProviderError("runtime_busy", "Runtime is busy")
        self.busy = True
        try:
            yield self.configuration_write_guard
        finally:
            if self.pending is None:
                self.busy = False

    @contextmanager
    def configuration_write_guard(self):
        self.deactivate()
        yield

    def start_task(self, operation):
        if self.fail_start:
            raise RuntimeError("Thread start failed")
        self.pending = operation

    def complete(self):
        operation, self.pending = self.pending, None
        try:
            operation()
        finally:
            self.busy = False

    def probe(self, revision, nonce):
        assert self.busy
        self.probes.append((revision.revision, nonce))
        return self.result

    def activate(self, revision):
        assert self.busy
        self.active = revision.revision
        self.epoch += 1

    def deactivate(self):
        assert self.busy
        self.active = None
        self.epoch += 1

    def state(self):
        return {"active_model_revision": self.active, "runtime_epoch": str(self.epoch)}


@pytest.fixture
def setup(tmp_path):
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    owner = build_test_model_provider(tmp_path / "provider.db", key)
    runtime = Runtime()
    adapter = ModelProviderHTTPAdapter(owner, management_guard=runtime.guard,
        probe=runtime.probe, activate=runtime.activate, deactivate=runtime.deactivate,
        runtime_state=runtime.state, approved_targets=ApprovedModelTargets([TARGET]),
        start_management_task=runtime.start_task)
    return owner, runtime, adapter


def save(adapter, *, operation="save1", expected=None, model="one", **limits):
    return adapter.dispatch("PUT", ROOT, {"endpoint": TARGET["endpoint"], "endpoint_scope": "external",
        "model": model, "timeout_seconds": 120, "api_key": "fixture-model-only-secret",
        "actor_id": "admin", "operation_id": operation, "expected_revision": expected, **limits}, role="gateway")


def test_revision_token_limits_round_trip_http_and_change_conflicts_with_replay(setup):
    owner, runtime, adapter = setup
    status, body = save(adapter, context_window_tokens=1048576, max_output_tokens=8192)
    assert status == 200
    revision = body["model_provider"]["configuration_revision"]
    assert body["model_provider"]["configuration"]["context_window_tokens"] == 1048576
    assert "context_window_tokens" not in owner.public_status()
    assert save(adapter, context_window_tokens=1048576, max_output_tokens=8192)[0] == 200
    assert save(adapter, context_window_tokens=65536, max_output_tokens=8192)[1]["error"]["code"] == "operation_conflict"
    preserved_status, preserved_body = save(adapter, operation="save2", expected=revision,
                                          timeout_seconds=60, api_key="rotated-fixture-only")
    assert preserved_status == 200
    assert (preserved_body["model_provider"]["configuration"]["context_window_tokens"],
            preserved_body["model_provider"]["configuration"]["max_output_tokens"]) == (1048576, 8192)
    revision = preserved_body["model_provider"]["configuration_revision"]
    verify(adapter, revision)
    runtime.complete()
    public = adapter.dispatch("GET", ROOT + "/status", None, role="gateway")[1]["model"]
    assert public["context_window_tokens"] == 1048576
    assert save(adapter, operation="bad", expected=revision, context_window_tokens=8191)[0] == 400
    assert owner.detail()["configuration_revision"] == revision


def test_explicit_default_limit_replay_preserves_old_hash_but_rejects_invalid_numeric_types(setup):
    owner, runtime, adapter = setup
    revision = save(adapter)[1]["model_provider"]["configuration_revision"]
    runtime.busy = True
    assert save(adapter, context_window_tokens=65536, max_output_tokens=4096)[0] == 200
    assert save(adapter, context_window_tokens=65536.0, max_output_tokens=4096)[0] == 400
    assert save(adapter, context_window_tokens=65536, max_output_tokens=4096.0)[0] == 400
    assert owner.detail()["configuration_revision"] == revision


def verify(adapter, revision, operation="test1"):
    return adapter.dispatch("POST", ROOT + "/test", {"expected_revision": revision,
        "actor_id": "admin", "operation_id": operation}, role="gateway")


def test_test_accepts_once_keeps_slot_until_activation_and_replays_original(setup):
    owner, runtime, adapter = setup
    revision = save(adapter)[1]["model_provider"]["configuration_revision"]
    assert verify(adapter, revision)[0] == 202
    assert runtime.busy and not runtime.probes and runtime.pending
    assert save(adapter, operation="save2", expected=revision)[0] == 409
    assert owner.detail()["configuration_revision"] == revision
    assert verify(adapter, revision)[1]["verification"]["state"] == "verifying"
    runtime.complete()
    assert not runtime.busy and runtime.active == revision and len(runtime.probes) == 1
    assert adapter.dispatch("GET", ROOT + "/status", None, role="gateway")[1]["model"]["readiness"] == "ready"
    assert verify(adapter, revision)[1]["verification"]["state"] == "verified"
    assert runtime.pending is None and len(runtime.probes) == 1


@pytest.mark.parametrize("reason", ["timeout", "rate_limited", "authentication_failed"])
def test_same_revision_failed_retest_never_restores_old_active_or_effective_ready(setup, reason):
    owner, runtime, adapter = setup
    revision = save(adapter)[1]["model_provider"]["configuration_revision"]
    verify(adapter, revision)
    runtime.complete()
    runtime.result = VerificationResult.failed(reason)
    verify(adapter, revision, "test2")
    runtime.complete()
    assert runtime.active is None and owner.detail()["readiness"] == "not_ready"
    assert owner.detail()["verification"]["state"] == "failed"
    assert adapter.dispatch("GET", ROOT + "/status", None, role="gateway")[1]["model"]["runtime"]["state"] == "unavailable"


def test_worker_start_failure_completes_durable_failure_and_never_requeues(setup):
    owner, runtime, adapter = setup
    revision = save(adapter)[1]["model_provider"]["configuration_revision"]
    runtime.fail_start = True
    assert verify(adapter, revision)[0] == 503
    assert owner.verification_operation("test1")["state"] == "failed"
    assert not runtime.busy
    assert verify(adapter, revision)[1]["verification"]["state"] == "failed"
    assert not runtime.probes


def test_delayed_save_delete_replay_cannot_deactivate_new_revision(setup):
    owner, runtime, adapter = setup
    first = save(adapter)[1]["model_provider"]["configuration_revision"]
    deletion = {"actor_id": "admin", "operation_id": "delete1", "expected_revision": first}
    assert adapter.dispatch("DELETE", ROOT, deletion, role="gateway")[0] == 200
    second = save(adapter, operation="save2", model="two")[1]["model_provider"]["configuration_revision"]
    verify(adapter, second)
    runtime.complete()
    before = runtime.state()
    assert save(adapter)[0] == 200
    assert adapter.dispatch("DELETE", ROOT, deletion, role="gateway")[0] == 200
    assert runtime.state() == before and owner.detail()["configuration_revision"] == second
    assert save(adapter, model="different")[1]["error"]["code"] == "operation_conflict"
    assert runtime.state() == before


def test_roles_exact_targets_and_masking(setup):
    owner, runtime, adapter = setup
    revision = save(adapter)[1]["model_provider"]["configuration_revision"]
    verify(adapter, revision)
    runtime.complete()
    assert adapter.dispatch("GET", ROOT, None, role="legacy_diagnosis")[0] == 403
    assert "fixture-model-only-secret" not in str(adapter.dispatch("GET", ROOT, None, role="gateway"))
    before = owner.detail(), runtime.state()
    for suffix in ("current-ready", "revision", "call-result"):
        for role in ("gateway", "legacy_diagnosis"):
            assert adapter.dispatch("POST", ROOT + "/legacy/" + suffix, {}, role=role) is None
    assert (owner.detail(), runtime.state()) == before
    denied = ApprovedModelTargets([])
    with pytest.raises(ModelProviderError):
        denied.require_allowed(TARGET["endpoint"], "external")
    for endpoint in (TARGET["endpoint"] + "/other", TARGET["endpoint"] + "?key=secret", "https://user:secret@models.example.test/v1"):
        with pytest.raises(ModelProviderError):
            ApprovedModelTargets([TARGET]).require_allowed(endpoint, "external")


def test_202_returns_before_blocking_sdk_close_and_never_starts_duplicate_worker(setup):
    import threading
    import time
    from apps.aiops_dsh_runtime.service import RuntimeService
    owner, fake, _ = setup
    entered, release = threading.Event(), threading.Event()
    class Adapter:
        active_model_revision = None
        def deactivate(self):
            entered.set()
            assert release.wait(3)
        def activate(self, revision):
            self.active_model_revision = revision.revision
    service = RuntimeService(Adapter(), verify_profile=lambda: "a" * 64)
    adapter = ModelProviderHTTPAdapter(owner, management_guard=service.management_guard,
        start_management_task=service.start_management_task, probe=fake.probe,
        activate=service.activate, deactivate=service.deactivate, runtime_state=service.runtime_state,
        approved_targets=ApprovedModelTargets([TARGET]))
    # Save candidate directly; the tested API is the asynchronous explicit test admission.
    revision = owner.save({"endpoint": TARGET["endpoint"], "endpoint_scope": "external", "model": "one",
        "timeout_seconds": 120, "api_key": "fixture"}, actor_id="admin")["configuration_revision"]
    began = time.monotonic()
    status, _ = verify(adapter, revision)
    assert status == 202 and time.monotonic() - began < 0.5
    assert entered.wait(1)
    assert verify(adapter, revision)[0] == 202
    assert save(adapter, expected=revision, operation="blocked")[0] == 409
    release.set()
    assert service.drain(3)


def test_restart_marks_abandoned_verification_failed_without_automatic_probe(setup):
    owner, runtime, adapter = setup
    revision = save(adapter)[1]["model_provider"]["configuration_revision"]
    verify(adapter, revision)
    owner.interrupt_verifications()
    assert owner.verification_operation("test1")["state"] == "failed"
    assert owner.detail()["verification"]["reason_code"] == "verification_interrupted"
    assert owner.detail()["readiness"] == "not_ready"
    assert verify(adapter, revision)[1]["verification"]["state"] == "failed"
    # Old in-memory operation would no longer claim/replay an interrupted durable test.
    runtime.complete()
    assert runtime.probes == [] and runtime.active is None


def test_matching_put_and_delete_replay_returns_while_management_slot_is_busy(setup):
    owner, runtime, adapter = setup
    first = save(adapter)
    revision = first[1]["model_provider"]["configuration_revision"]

    runtime.busy = True
    epoch_before = runtime.epoch
    replay = save(adapter, operation="save1", expected=None)
    assert replay[0] == 200
    assert replay[1]["model_provider"]["configuration_revision"] == revision
    assert runtime.epoch == epoch_before
    runtime.busy = False

    deleted = adapter.dispatch("DELETE", ROOT, {
        "actor_id": "admin", "operation_id": "delete1", "expected_revision": revision,
    }, role="gateway")
    assert deleted[0] == 200
    second = save(adapter, operation="save2", expected=None, model="two")
    second_revision = second[1]["model_provider"]["configuration_revision"]

    runtime.busy = True
    epoch_before = runtime.epoch
    late_delete = adapter.dispatch("DELETE", ROOT, {
        "actor_id": "admin", "operation_id": "delete1", "expected_revision": revision,
    }, role="gateway")
    assert late_delete[0] == 200
    assert runtime.epoch == epoch_before
    assert owner.detail()["configuration_revision"] == second_revision
