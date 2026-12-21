"""Public parent ownership failures, without a native child or listening socket."""
from contextlib import suppress
import threading
import time
from types import SimpleNamespace

import pytest

from aiops.contracts.dsh_model_provider import ProviderRevision, VerificationResult
from apps.aiops_dsh_runtime.lifecycle import RuntimeLifecycle
from apps.aiops_dsh_runtime.model_provider_http import ModelProviderHTTPAdapter
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshRuntimeError
from apps.aiops_dsh_runtime.service import RuntimeService, RuntimeErrorResponse
from apps.aiops_dsh_runtime.lifecycle_budget import DeadlineExpired
from tests.model_provider_support import build_test_model_provider


ENDPOINT = "https://models.example.test/v1"
TARGET = {"endpoint": ENDPOINT, "endpoint_scope": "external", "protocol": "openai-completions"}
REVISION = ProviderRevision("revision", ENDPOINT, "external", "model", 10, "synthetic")
ROOT = "/internal/v1/model-provider"


class Rig:
    """Controlled external resource operations; the parent under test is real."""

    def __init__(self, path):
        self.path = path
        self.errors, self.hooks = {}, {}
        self.events, self.sdks, self.transports, self.close_threads = [], [], [], []
        self.targets = ApprovedModelTargets([TARGET])
        self.runtime = NativeModelRuntime(
            DshRuntimeConfig(dsh_home=path / "home", workspace=path / "work"),
            self.targets, sdk_factory=self.sdk, transport_factory=self.transport,
            tool_proxy_factory=lambda identity: SimpleNamespace(patch=self.patch, attach=self.attach,
                detach=self.detach, clear=self.clear))

    def step(self, name):
        self.events.append(name)
        if name in self.hooks:
            self.hooks[name]()
        if name in self.errors:
            raise self.errors[name]

    def sdk(self, config):
        self.step("sdk_construct")
        sdk = Sdk(self, config)
        self.sdks.append(sdk)
        return sdk

    def transport(self, *args, **kwargs):
        self.step("transport_construct")
        transport = Transport(self)
        self.transports.append(transport)
        return transport

    def patch(self):
        self.step("patch")
        return self.path / "tool.patch.yml"

    def attach(self, client):
        self.step("attach")

    def detach(self):
        self.step("detach")

    def clear(self):
        pass

    @property
    def state(self):
        return "disabled"


class Sdk:
    def __init__(self, rig, config):
        self.rig, self.config = rig, config
        self.close_calls = 0

    @property
    def alive(self):
        return True  # Deliberately cannot certify resource exit.

    @property
    def client(self):
        self.rig.step("client")
        return object()

    def start(self):
        self.rig.step("sdk_start")

    def close(self):
        self.close_calls += 1
        self.rig.close_threads.append(threading.current_thread())
        self.rig.step("sdk_close")

    def query(self, native_id, **kwargs):
        self.rig.step("query")
        return {"native_id": native_id, "execution": "not_started", "last_seq": -1}

    def dispatch(self, *args, **kwargs):
        self.rig.step("prompt")

    def wait(self, *args):
        self.rig.step("wait")


class Transport:
    base_url, marker = "http://127.0.0.1:1/v1", "synthetic"

    def __init__(self, rig):
        self.rig, self.close_calls = rig, 0

    def start(self):
        self.rig.step("transport_start")

    def close(self):
        self.close_calls += 1
        self.rig.step("transport_close")


def check_sealed(rig):
    runtime = rig.runtime
    before = list(rig.events)
    operations = [runtime.start, lambda: runtime.activate(REVISION), runtime.deactivate,
                  lambda: runtime.probe(REVISION, "nonce"), lambda: runtime.query("native"),
                  lambda: runtime.dispatch("native", "content", action="start"),
                  lambda: runtime.wait("native"), lambda: runtime.image_delivery({"native_id": "native"}),
                  lambda: runtime.parent_result({"native_id": "native", "model_revision": REVISION.revision})]
    for operation in operations:
        with pytest.raises((DshRuntimeError, DeadlineExpired)):
            operation()
    assert rig.events == before  # No external construction, prompt, query, or resume.
    assert not runtime.alive and runtime.active_model_revision is None
    service = RuntimeService(runtime, verify_profile=lambda: "a" * 64)
    assert service.health()["ready"] is False
    with pytest.raises(RuntimeErrorResponse):
        service.view("native")
    with pytest.raises((DshRuntimeError, RuntimeErrorResponse, DeadlineExpired)):
        service.activate(REVISION)


def retry_original_resources(rig):
    resources = [*rig.sdks, *rig.transports]
    before = [resource.close_calls for resource in resources]
    rig.errors.clear()
    # Even a None cleanup return cannot unseal this failed instance.
    assert rig.runtime.close() is None
    assert [resource.close_calls for resource in resources] == [count + 1 for count in before]
    check_sealed(rig)
    assert rig.runtime.close() is None
    assert [resource.close_calls for resource in resources] == [count + 2 for count in before]


@pytest.mark.parametrize("phase", ["patch", "sdk_construct", "sdk_start"])
def test_history_start_failure_preserves_origin_and_closes_acquired_sdk(tmp_path, phase):
    rig = Rig(tmp_path)
    origin, cleanup = LookupError("start"), OSError("close")
    rig.errors.update({phase: origin, "sdk_close": cleanup})
    with pytest.raises(LookupError) as caught:
        rig.runtime.start()
    assert caught.value is origin
    if rig.sdks:
        assert rig.sdks[0].close_calls == 1
        assert cleanup in caught.value.__cause__.exceptions
    check_sealed(rig)
    retry_original_resources(rig)


@pytest.mark.parametrize("phase", ["transport_construct", "transport_start", "patch",
                                    "sdk_construct", "sdk_start", "client", "attach"])
def test_activation_partial_failure_cleans_every_acquired_resource_without_fallback(tmp_path, phase):
    rig = Rig(tmp_path)
    origin = LookupError(phase)
    rig.errors[phase] = origin
    rig.errors.update(sdk_close=OSError("sdk cleanup"), transport_close=OSError("relay cleanup"))
    with pytest.raises(LookupError) as caught:
        rig.runtime.activate(REVISION)
    assert caught.value is origin
    assert all(resource.close_calls == 1 for resource in [*rig.sdks, *rig.transports])
    assert "detach" in rig.events and "prompt" not in rig.events
    assert len(rig.sdks) <= 1  # No history owner after the failed active owner.
    check_sealed(rig)
    retry_original_resources(rig)


@pytest.mark.parametrize("phases", [("detach",), ("sdk_close",), ("transport_close",),
                                     ("detach", "sdk_close", "transport_close")])
@pytest.mark.parametrize("operation", ["activate", "deactivate", "close"])
def test_retirement_failure_retains_the_original_owner_and_attempts_other_cleanup(tmp_path, phases, operation):
    rig = Rig(tmp_path)
    rig.runtime.activate(REVISION)
    errors = {phase: LookupError(phase) for phase in phases}
    rig.errors.update(errors)
    with pytest.raises(LookupError) as caught:
        rig.runtime.activate(REVISION) if operation == "activate" else getattr(rig.runtime, operation)()
    assert caught.value is errors[phases[0]]
    assert rig.sdks[0].close_calls == rig.transports[0].close_calls == 1
    if len(phases) > 1:
        assert caught.value.__cause__.exceptions == tuple(errors[phase] for phase in phases[1:])
    check_sealed(rig)
    retry_original_resources(rig)


def test_cleanup_false_is_an_exception_and_cannot_be_swallowed_by_service(tmp_path):
    rig = Rig(tmp_path)
    rig.runtime.start()
    # An explicit incomplete external Adapter return is not a successful close.
    rig.sdks[0].close = lambda: False
    service = RuntimeService(rig.runtime, verify_profile=lambda: "a" * 64)
    with pytest.raises(DshRuntimeError):
        service.close()
    check_sealed(rig)


def test_normal_explicit_switch_and_pure_target_rejection_preserve_public_behavior(tmp_path):
    rig = Rig(tmp_path)
    runtime = rig.runtime
    runtime.start()
    runtime.activate(REVISION)
    assert runtime.active_model_revision == REVISION.revision and runtime.alive
    before = list(rig.events)
    bad = ProviderRevision("bad", "https://other.example.test/v1", "external", "model", 10, "key")
    with pytest.raises(ValueError):
        runtime.activate(bad)
    assert rig.events == before and runtime.active_model_revision == REVISION.revision
    runtime.deactivate()
    assert runtime.active_model_revision is None and runtime.alive
    assert runtime.query("native")["execution"] == "not_started"
    runtime.close()
    runtime.close()
    assert not runtime.alive
    assert all(sdk.close_calls == 1 for sdk in rig.sdks)
    assert rig.transports[0].close_calls == 1


def blocked(rig, phase):
    entered, release = threading.Event(), threading.Event()
    def hold():
        entered.set()
        assert release.wait(3)
    rig.hooks[phase] = hold
    return entered, release


def launch(operation):
    errors = []
    def run():
        try:
            operation()
        except BaseException as error:
            errors.append(error)
    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def join(thread):
    thread.join(3)
    assert not thread.is_alive()


@pytest.mark.parametrize("phase", ["sdk_start", "attach"])
def test_close_racing_late_start_or_attach_never_publishes_or_replaces_owner(tmp_path, phase):
    rig = Rig(tmp_path)
    entered, release = blocked(rig, phase)
    operation = rig.runtime.start if phase == "sdk_start" else lambda: rig.runtime.activate(REVISION)
    worker, errors = launch(operation)
    assert entered.wait(1)
    assert not rig.runtime.alive  # Acquisition is not publication of a ready SDK.
    closing, close_errors = launch(rig.runtime.close)
    try:
        deadline = time.monotonic() + 1
        closed_seen = False
        while time.monotonic() < deadline:
            try:
                rig.runtime.query("native")
            except RuntimeError as error:
                if getattr(error, "code", None) == "runtime_closed":
                    closed_seen = True
                    break
            threading.Event().wait(.001)
        assert closed_seen and not rig.runtime.alive
        release.set()
        join(worker)
        join(closing)
        assert len(errors) == 1 and errors[0].code == "runtime_closed"
        assert close_errors == []  # Cleanup returned, but failure stays latched.
        assert len(rig.sdks) == 1 and rig.sdks[0].close_calls >= 2
        check_sealed(rig)
    finally:
        release.set()
        join(worker)
        join(closing)


def test_reader_finishes_before_retirement_and_replacement(tmp_path):
    rig = Rig(tmp_path)
    rig.runtime.start()
    entered, release = blocked(rig, "query")
    reader, read_errors = launch(lambda: rig.runtime.query("native"))
    assert entered.wait(1)
    switching = threading.Event()
    def activate():
        switching.set()
        rig.runtime.activate(REVISION)
    worker, errors = launch(activate)
    try:
        assert switching.wait(1)
        assert not threading.Event().wait(.03)
        assert rig.sdks[0].close_calls == 0 and rig.transports == []
        release.set()
        join(reader)
        join(worker)
        assert not read_errors and not errors
        assert rig.runtime.active_model_revision == REVISION.revision
    finally:
        release.set()
        join(reader)
        join(worker)
        rig.runtime.close()


def test_reader_timeout_retains_sdk_until_reader_exits_and_close_is_retried(tmp_path):
    rig = Rig(tmp_path)
    rig.runtime.start()
    entered, release = threading.Event(), threading.Event()
    def read():
        entered.set()
        assert release.wait(15)
    rig.hooks["query"] = read
    reader, errors = launch(lambda: rig.runtime.query("native"))
    assert entered.wait(1)
    try:
        started = time.monotonic()
        with pytest.raises(DshRuntimeError) as caught:
            rig.runtime.close()
        assert caught.value.code == "runtime_busy"
        assert 9.5 <= time.monotonic() - started < 12
        assert rig.sdks[0].close_calls == 0 and rig.transports == []
        check_sealed(rig)
    finally:
        release.set()
        join(reader)
        rig.runtime.close()
    assert not errors and rig.sdks[0].close_calls == 1


def test_none_cleanup_with_a_live_external_worker_never_unseals_failed_owner(tmp_path):
    rig = Rig(tmp_path)
    release, entered = threading.Event(), threading.Event()
    def external_work():
        entered.set()
        assert release.wait(3)
    worker, errors = launch(external_work)
    assert entered.wait(1)
    rig.errors["sdk_start"] = LookupError("startup uncertain")
    try:
        with pytest.raises(LookupError):
            rig.runtime.start()
        assert worker.is_alive() and rig.sdks[0].close_calls == 1
        retry_original_resources(rig)
        assert worker.is_alive()  # None was not a thread/SDK/native exit certificate.
    finally:
        release.set()
        join(worker)
    assert not errors


class Server:
    """Lifecycle consumer with no socket, HTTP implementation, or process."""
    def __init__(self):
        self.stop = threading.Event()

    def serve_forever(self, **kwargs):
        assert self.stop.wait(3)

    def shutdown(self):
        self.stop.set()

    def server_close(self):
        self.stop.set()


@pytest.mark.parametrize("failure", ["exception", "blocked"])
def test_real_lifecycle_reports_parent_cleanup_failure_or_timeout_and_restores_signals(tmp_path, failure):
    import signal
    rig = Rig(tmp_path)
    service = RuntimeService(rig.runtime, verify_profile=lambda: "a" * 64)
    service.start()
    if failure == "exception":
        rig.errors["sdk_close"] = LookupError("cleanup")
        entered = release = None
    else:
        entered, release = blocked(rig, "sdk_close")
        rig.errors["sdk_close"] = LookupError("late cleanup failure after outer timeout")
    lifecycle = RuntimeLifecycle(service, Server(), drain_seconds=0, close_seconds=.05)
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    lifecycle.request_stop()
    try:
        assert lifecycle.run() == 1
        assert lifecycle.shutdown_failures == ["sdk:LookupError" if failure == "exception" else "sdk:timeout"]
        assert all(signal.getsignal(sig) is handler for sig, handler in previous.items())
        if entered:
            assert entered.is_set() and any(thread.is_alive() for thread in rig.close_threads)
    finally:
        if release:
            release.set()
        for thread in rig.close_threads:
            if thread is not threading.current_thread():
                join(thread)
    # Outer timeout cannot interrupt close; its later failure must retain the owner.
    rig.hooks.clear()
    retry_original_resources(rig)


@pytest.mark.parametrize("failure", ["deactivate", "activate"])
def test_real_http_provider_failure_is_durable_without_replacement_or_replay(tmp_path, failure):
    rig = Rig(tmp_path)
    key = tmp_path / "synthetic-key"
    key.write_bytes(b"k" * 32)
    db = tmp_path / "provider.db"
    owner = build_test_model_provider(db, key, clock=lambda: 1000)
    revision = owner.save({"endpoint": ENDPOINT, "endpoint_scope": "external", "model": "model",
                           "timeout_seconds": 10, "api_key": "synthetic"}, actor_id="admin")["configuration_revision"]
    service = RuntimeService(rig.runtime, verify_profile=lambda: "a" * 64, model_provider=owner)
    service.start()
    probes = []
    def probe(candidate, nonce):
        probes.append(candidate.revision)
        return VerificationResult.succeeded(latency_ms=1, provider_summary="controlled boundary only")
    http = ModelProviderHTTPAdapter(owner, management_guard=service.management_guard,
        start_management_task=service.start_management_task, probe=probe, activate=service.activate,
        deactivate=service.deactivate, runtime_state=service.runtime_state, approved_targets=rig.targets)
    if failure == "deactivate":
        rig.errors["sdk_close"] = LookupError("deactivate cleanup")
    else:
        rig.errors["transport_start"] = LookupError("activate startup")
    payload = {"actor_id": "admin", "operation_id": "test-owner", "expected_revision": revision}
    try:
        assert http.dispatch("POST", ROOT + "/test", payload, role="gateway")[0] == 202
        assert service.drain(2)
        assert owner.verification_operation("test-owner")["state"] == "failed"
        assert probes == ([] if failure == "deactivate" else [revision])
        assert service.health()["ready"] is False
        before = list(rig.events)
        assert http.dispatch("POST", ROOT + "/test", payload, role="gateway")[1]["verification"]["state"] == "failed"
        assert http.dispatch("GET", ROOT + "/status", None, role="gateway")[1]["model"]["readiness"] == "not_ready"
        assert rig.events == before
        reopened = build_test_model_provider(db, key, clock=lambda: 1000)
        assert reopened.verification_operation("test-owner")["state"] == "failed"
        check_sealed(rig)
    finally:
        rig.errors.clear()
        with suppress(DshRuntimeError):
            service.close()
