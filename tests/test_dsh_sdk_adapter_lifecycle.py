"""Real SDK Adapter ownership through public APIs; no SDK child or socket."""
from contextlib import suppress
from pathlib import Path
import signal
import threading
from types import SimpleNamespace

import pytest

from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshRuntimeError, DshSdkAdapter
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_provider_http import ModelProviderHTTPAdapter
from apps.aiops_dsh_runtime.service import RuntimeService
from apps.aiops_dsh_runtime.lifecycle import RuntimeLifecycle
from tests.model_provider_support import build_test_model_provider


class Interrupted(BaseException):
    pass


def launch(action):
    errors = []
    def run():
        try:
            action()
        except BaseException as error:
            errors.append(error)
    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def joined(thread):
    thread.join(3)
    assert not thread.is_alive()


def chain_contains(error, expected):
    if error is expected:
        return True
    children = getattr(error, "exceptions", ())
    return any(chain_contains(child, expected) for child in children) or (
        error.__cause__ is not None and chain_contains(error.__cause__, expected))


class Rig:
    """Only the external SDK harness/client/session is controlled."""
    def __init__(self, path):
        self.config = DshRuntimeConfig(dsh_home=path / "home", workspace=path / "work",
            runtime_dir=path / "runtime", dsh_bin=Path("/bin/true"))
        self.adapters, self.harnesses, self.events = [], [], []
        self.start_error = self.close_error = self.factory_error = self.client_error = None
        self.start_result = self.close_result = None
        self.start_hook = self.close_hook = self.factory_hook = lambda: None
        self.releases, self.workers, self.close_threads = [], [], []
        self.factory_calls = 0

    @property
    def requests(self):
        return self.config.resolved_runtime_dir / "native-history" / "requests"

    def file(self, *, directory=False):
        path = self.requests / ("request-broken.json" if directory else "request-evidence.json")
        if directory:
            path.mkdir()
        else:
            path.write_text("owned cleanup witness")
        return path

    def adapter(self, config=None):
        if config is not None:
            self.config = config
        adapter = DshSdkAdapter(self.config, harness_factory=self.factory,
                                version_provider=lambda _: "0.2.1rc2")
        self.adapters.append(adapter)
        return adapter

    def factory(self, **kwargs):
        self.factory_calls += 1
        if self.factory_error is not None:
            raise self.factory_error
        harness = Harness(self)
        self.harnesses.append(harness)
        self.factory_hook()
        return harness

    def started(self, name):
        self.events.append(name)
        self.start_hook()
        if self.start_error is not None:
            raise self.start_error
        return self.start_result

    def blocked(self):
        entered, release = threading.Event(), threading.Event()
        self.releases.append(release)
        def wait():
            entered.set()
            assert release.wait(3)
        return entered, release, wait

    def external_worker(self):
        entered, release, wait = self.blocked()
        thread, errors = launch(wait)
        self.workers.append((thread, errors))
        assert entered.wait(1)
        return thread, release

    def finish(self):
        for release in self.releases:
            release.set()
        for thread, errors in self.workers:
            joined(thread)
            assert not errors
        for thread in self.close_threads:
            if thread is not threading.current_thread():
                joined(thread)
        self.close_error = self.close_result = None
        self.close_hook = lambda: None
        for directory in self.requests.glob("request-*.*"):
            if directory.is_dir():
                directory.rmdir()
        for adapter in self.adapters:
            with suppress(BaseException):
                adapter.close()


class Harness:
    def __init__(self, rig):
        self.rig, self.close_calls = rig, 0
        self.connection = Client(rig)

    @property
    def client(self):
        if self.rig.client_error is not None:
            raise self.rig.client_error
        return self.connection

    def start(self):
        return self.rig.started("harness.start")

    def close(self):
        self.close_calls += 1
        self.rig.close_threads.append(threading.current_thread())
        self.rig.close_hook()
        if self.rig.close_error is not None:
            raise self.rig.close_error
        return self.rig.close_result

    def start_session(self, identifier):
        self.rig.events.append("start_session")
        return Session(self.rig, identifier)

    def resume_session(self, identifier):
        self.rig.events.append("resume_session")
        return Session(self.rig, identifier)


class Client:
    def __init__(self, rig):
        self.rig = rig

    def start(self):
        return self.rig.started("client.start")

    def request(self, *args, **kwargs):
        self.rig.events.append("request")

    def session_prompt(self, *args, **kwargs):
        self.rig.events.append("prompt")
        return "receipt"


class Session:
    def __init__(self, rig, identifier):
        self.rig, self.identifier = rig, identifier

    def run(self, *args, **kwargs):
        self.rig.events.append("session.run")
        return SimpleNamespace(session_id=self.identifier, final_response="answer", finish_reason="completed")


@pytest.fixture
def rig(tmp_path):
    value = Rig(tmp_path)
    try:
        yield value
    finally:
        value.finish()


def assert_sealed(rig, adapter):
    before = (rig.factory_calls, list(rig.events))
    actions = [lambda: adapter.client, adapter.start,
        lambda: adapter.submit("cached", "input"), lambda: adapter.resume("cached"),
        lambda: adapter.continue_session("cached", "input"), lambda: adapter.history("cached"),
        lambda: adapter.query("cached"), lambda: adapter.dispatch("cached", "input", action="continue"),
        lambda: adapter.wait("cached")]
    for action in actions:
        with pytest.raises(DshRuntimeError):
            action()
    assert adapter.alive is False
    assert (rig.factory_calls, rig.events) == before


@pytest.mark.parametrize("phase,kind,cleanup,history_error", [
    ("harness", "error", "error", False), ("client", "error", "false", False),
    ("harness", "false", "none", True), ("client", "false", "error", True),
    ("harness", "base", "none", False), ("client_property", "error", "error", False),
    ("factory", "error", "none", False),
])
def test_failed_start_retains_harness_and_closes_history(rig, phase, kind, cleanup, history_error):
    from dataclasses import replace
    rig.config = replace(rig.config, initialize_model=phase == "harness")
    cause = Interrupted("startup") if kind == "base" else LookupError("startup")
    clean_error = RuntimeError("cleanup")
    rig.close_error = clean_error if cleanup == "error" else None
    rig.close_result = False if cleanup == "false" else None
    witnesses = []
    def begin():
        witnesses.append(rig.file(directory=history_error))
    rig.start_hook = begin
    if phase == "factory":
        rig.factory_error = cause
    elif phase == "client_property":
        rig.client_error = cause
    elif kind == "false":
        rig.start_result = False
    else:
        rig.start_error = cause
    adapter = rig.adapter()
    with pytest.raises(BaseException) as caught:
        adapter.start()
    if kind != "false":
        assert caught.value is cause
    else:
        assert isinstance(caught.value, DshRuntimeError)
    if cleanup == "error" and rig.harnesses:
        assert chain_contains(caught.value, clean_error)
    if cleanup == "false" or history_error:
        assert caught.value.__cause__ is not None
    if witnesses and not history_error:
        assert not witnesses[0].exists()
    assert_sealed(rig, adapter)
    rig.close_error = rig.close_result = rig.client_error = None
    if history_error:
        witnesses[0].rmdir()
    adapter.close()
    if rig.harnesses:
        assert rig.harnesses[0].close_calls == 2
    assert_sealed(rig, adapter)
    assert rig.factory_calls == 1


@pytest.mark.parametrize("cleanup,history_error", [("error", False), ("false", False),
                                                      ("none", True), ("base", True)])
def test_close_attempts_both_resources_and_retries_same_harness(rig, cleanup, history_error):
    adapter = rig.adapter()
    adapter.start()
    worker, release = rig.external_worker()
    witness = rig.file(directory=history_error)
    error = Interrupted("close") if cleanup == "base" else LookupError("close")
    rig.close_error = error if cleanup in {"error", "base"} else None
    rig.close_result = False if cleanup == "false" else None
    with pytest.raises(BaseException) as caught:
        adapter.close()
    if rig.close_error is not None:
        assert caught.value is error
    if not history_error:
        assert not witness.exists()
    else:
        witness.rmdir()
    rig.close_error = rig.close_result = None
    adapter.close()  # None is only this invocation's return: external work still lives.
    assert worker.is_alive() and rig.harnesses[0].close_calls == 2
    assert_sealed(rig, adapter)
    rig.close_hook = release.set
    adapter.close()
    joined(worker)
    assert rig.harnesses[0].close_calls == 3


@pytest.mark.parametrize("state", ["failed_start", "failed_close", "closed"])
def test_failed_or_closed_adapter_rejects_every_public_action(rig, state):
    adapter = rig.adapter()
    if state == "failed_start":
        rig.start_error = LookupError("start")
        with pytest.raises(LookupError):
            adapter.start()
    else:
        adapter.resume("cached")
        if state == "failed_close":
            rig.close_result = False
            with pytest.raises(DshRuntimeError):
                adapter.close()
        else:
            adapter.close()
    assert_sealed(rig, adapter)


@pytest.mark.parametrize("phase", ["factory", "harness", "client"])
def test_close_wins_late_harness_construction_and_start(rig, phase):
    from dataclasses import replace
    rig.config = replace(rig.config, initialize_model=phase != "client")
    entered, release, wait = rig.blocked()
    if phase == "factory":
        rig.factory_hook = wait
    else:
        rig.start_hook = wait
    adapter = rig.adapter()
    starter, start_errors = launch(adapter.start)
    assert entered.wait(1)
    closed = threading.Event()
    closer, close_errors = launch(adapter.close)
    probes = []
    def witness_closed():
        try:
            adapter.wait("late")
        except DshRuntimeError as error:
            if error.code == "runtime_closed":
                closed.set()
    try:
        for _ in range(5):
            probe, errors = launch(witness_closed)
            probes.append((probe, errors))
            if closed.wait(.05):
                break
        assert closed.is_set()  # Public rejection witnesses close before external start returns.
    finally:
        release.set()
        joined(starter)
        joined(closer)
        for probe, errors in probes:
            joined(probe)
            assert not errors
    assert len(start_errors) == 1 and start_errors[0].code == "runtime_closed"
    assert not close_errors
    assert rig.factory_calls == 1 and rig.harnesses[0].close_calls >= 2
    assert ("harness.start" in rig.events) is (phase == "harness")
    assert ("client.start" in rig.events) is (phase == "client")
    assert_sealed(rig, adapter)


class PassiveServer:
    def __init__(self):
        self.stop = threading.Event()

    def serve_forever(self, **kwargs):
        assert self.stop.wait(3)

    def shutdown(self):
        self.stop.set()

    def server_close(self):
        self.stop.set()


def parent_service(rig, owner=None):
    runtime = NativeModelRuntime(rig.config, ApprovedModelTargets([]), sdk_factory=rig.adapter)
    return runtime, RuntimeService(runtime, verify_profile=lambda: "a" * 64, model_provider=owner)


@pytest.mark.parametrize("failure", ["error", "false", "timeout", "startup"])
def test_real_parent_service_lifecycle_observes_sdk_cleanup_failure(rig, failure):
    runtime, service = parent_service(rig)
    primary = LookupError("same SDK error")
    release = None
    if failure == "startup":
        rig.start_error = primary
    elif failure == "false":
        rig.close_result = False
    else:
        rig.close_error = primary
        if failure == "timeout":
            entered, release, rig.close_hook = rig.blocked()
    lifecycle = RuntimeLifecycle(service, PassiveServer(), drain_seconds=0, close_seconds=.05)
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    lifecycle.request_stop()
    try:
        if failure == "startup":
            with pytest.raises(LookupError) as caught:
                lifecycle.run()
            assert caught.value is primary
        else:
            assert lifecycle.run() == 1
            expected = {"error": "sdk:LookupError", "false": "sdk:DshRuntimeError", "timeout": "sdk:timeout"}
            assert lifecycle.shutdown_failures == [expected[failure]]
    finally:
        if release is not None:
            assert entered.is_set()
            release.set()
            for thread in rig.close_threads:
                if thread is not threading.current_thread():
                    joined(thread)
    assert {sig: signal.getsignal(sig) for sig in previous} == previous
    before = rig.harnesses[0].close_calls
    rig.close_error = rig.close_result = None
    service.close()
    assert rig.harnesses[0].close_calls == before + 1
    assert rig.factory_calls == 1 and runtime.alive is False


@pytest.mark.parametrize("cleanup", ["error", "false"])
def test_sdk_cleanup_failure_is_durable_before_provider_probe(rig, tmp_path, cleanup):
    db, key = tmp_path / "provider.db", tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    owner = build_test_model_provider(db, key)
    detail = owner.save({"endpoint": "https://models.example.test/v1", "endpoint_scope": "external",
        "model": "fixture", "timeout_seconds": 10, "api_key": "synthetic"}, actor_id="operator")
    revision = detail["configuration_revision"]
    runtime, service = parent_service(rig, owner)
    service.start()
    probe_calls = []
    def no_probe(*args):
        probe_calls.append(args)
        raise AssertionError("cleanup failure must precede probe")
    http = ModelProviderHTTPAdapter(owner, management_guard=service.management_guard,
        start_management_task=service.start_management_task, probe=no_probe,
        activate=service.activate, deactivate=service.deactivate, runtime_state=service.runtime_state,
        approved_targets=ApprovedModelTargets([{"endpoint": "https://models.example.test/v1",
            "endpoint_scope": "external", "protocol": "openai-completions"}]))
    rig.close_error = LookupError("cleanup") if cleanup == "error" else None
    rig.close_result = False if cleanup == "false" else None
    payload = {"operation_id": "sdk-cleanup-test", "actor_id": "operator", "expected_revision": revision}
    root = "/internal/v1/model-provider"
    assert http.dispatch("POST", root + "/test", payload, role="gateway")[0] == 202
    assert service.drain(2)
    failed = owner.verification_operation(payload["operation_id"])
    assert failed["state"] == "failed"
    assert owner.detail()["readiness"] == "not_ready"
    before = (rig.factory_calls, rig.harnesses[0].close_calls)
    assert http.dispatch("POST", root + "/test", payload, role="gateway")[0] == 202
    assert http.dispatch("GET", root, None, role="gateway")[0] == 200
    reopened = build_test_model_provider(db, key)
    assert reopened.verification_operation(payload["operation_id"]) == failed
    assert not probe_calls and (rig.factory_calls, rig.harnesses[0].close_calls) == before
    assert runtime.active_model_revision is None and not runtime.alive
    rig.close_error = rig.close_result = None
    service.close()
    assert rig.harnesses[0].close_calls == before[1] + 1 and rig.factory_calls == 1


def test_concurrent_close_serializes_cleanup_without_losing_harness(rig):
    adapter = rig.adapter()
    adapter.start()
    entered, release, wait = rig.blocked()
    active, maximum = 0, 0
    count_lock = threading.Lock()
    def cleanup():
        nonlocal active, maximum
        with count_lock:
            active += 1
            maximum = max(active, maximum)
        try:
            wait()
            raise LookupError("same pending resource")
        finally:
            with count_lock:
                active -= 1
    rig.close_hook = cleanup
    first, first_errors = launch(adapter.close)
    assert entered.wait(1)
    second, second_errors = launch(adapter.close)
    release.set()
    joined(first)
    joined(second)
    assert len(first_errors) == len(second_errors) == 1
    assert isinstance(first_errors[0], LookupError) and isinstance(second_errors[0], LookupError)
    assert maximum == 1 and rig.harnesses[0].close_calls == 2
    rig.close_hook = lambda: None
    adapter.close()
    assert rig.harnesses[0].close_calls == 3 and rig.factory_calls == 1


def test_release_rejection_acquires_nothing_and_can_be_corrected(rig):
    versions = ["wrong"]
    adapter = DshSdkAdapter(rig.config, harness_factory=rig.factory,
                            version_provider=lambda _: versions[0])
    rig.adapters.append(adapter)
    with pytest.raises(DshRuntimeError) as caught:
        adapter.start()
    assert caught.value.code == "runtime_version_mismatch" and rig.factory_calls == 0
    versions[0] = "0.2.1rc2"
    adapter.start()
    assert rig.factory_calls == 1


def test_reentrant_start_cannot_replace_an_acquired_harness(rig):
    adapter = rig.adapter()
    rig.start_hook = adapter.start
    with pytest.raises(DshRuntimeError):
        adapter.start()
    assert rig.factory_calls == 1 and rig.harnesses[0].close_calls == 1
    assert_sealed(rig, adapter)
