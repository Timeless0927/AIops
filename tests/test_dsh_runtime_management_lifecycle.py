"""Management launch failure through public Service/HTTP and real owned SQLite."""
import threading

import pytest

from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryReceipts
from apps.aiops_dsh_runtime.model_provider_http import ModelProviderHTTPAdapter
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.service import RuntimeErrorResponse, RuntimeService
from tests.model_provider_support import build_test_model_provider

ROOT = "/internal/v1/model-provider"
TARGET = {"endpoint": "https://models.example.test/v1", "endpoint_scope": "external",
          "protocol": "openai-completions"}


class ExternalIO:
    """No SDK or I/O: only the external runtime/probe boundary is controlled."""
    alive = True
    active_model_revision = None

    def __init__(self):
        self.tasks = self.prompts = self.probes = self.closes = 0

    def task(self):
        self.tasks += 1

    def dispatch(self, *args, **kwargs):
        self.prompts += 1
        raise AssertionError("Management launch must not dispatch a prompt")

    def probe(self, *args):
        self.probes += 1
        raise AssertionError("Failed launch must not run a probe")

    def activate(self, revision):
        raise AssertionError("Failed launch must not activate")

    def deactivate(self):
        raise AssertionError("Failed launch must not deactivate")

    def close(self):
        self.closes += 1


def refuse_start(monkeypatch, failure):
    attempts = []

    def start(thread):
        # A real Thread exists, but the replacement raises before native start.
        assert isinstance(thread, threading.Thread) and thread.ident is None
        attempts.append(thread.name)
        raise failure

    monkeypatch.setattr(threading.Thread, "start", start)
    return attempts


def assert_guard_reusable_once(service):
    assert service.drain(0)
    with service.management_guard():
        assert not service.drain(0)
        with pytest.raises(RuntimeErrorResponse) as busy:
            with service.management_guard():
                pytest.fail("A second guard acquired an already held slot")
        assert (busy.value.status, busy.value.code) == (409, "runtime_busy")
    assert service.drain(0)


class LaunchInterrupted(BaseException):
    pass


@pytest.mark.parametrize("failure_type", [RuntimeError, LaunchInterrupted])
def test_start_failure_preserves_exception_and_close_can_follow(monkeypatch, failure_type):
    external = ExternalIO()
    service = RuntimeService(external, verify_profile=lambda: "a" * 64)
    failure = failure_type("effect-before thread start failure")
    attempts = refuse_start(monkeypatch, failure)
    with pytest.raises(failure_type) as caught:
        with service.management_guard():
            service.start_management_task(external.task)
    assert caught.value is failure
    assert attempts == ["dsh-model-verification"]
    assert_guard_reusable_once(service)
    assert (external.tasks, external.prompts, external.probes) == (0, 0, 0)
    service.close()
    assert external.closes == 1


def test_http_launch_failure_is_durable_and_passive_replays_never_requeue(tmp_path, monkeypatch):
    key = tmp_path / "synthetic-key"
    key.write_bytes(b"k" * 32)
    db_path = tmp_path / "provider.db"
    external = ExternalIO()

    def construct():
        owner = build_test_model_provider(db_path, key, clock=lambda: 1700000000.0)
        service = RuntimeService(external, verify_profile=lambda: "a" * 64,
            model_provider=owner, image_receipts=ImageDeliveryReceipts(db_path))
        http = ModelProviderHTTPAdapter(owner, management_guard=service.management_guard,
            start_management_task=service.start_management_task, probe=external.probe,
            activate=service.activate, deactivate=service.deactivate,
            runtime_state=service.runtime_state, approved_targets=ApprovedModelTargets([TARGET]))
        return owner, service, http

    owner, service, http = construct()
    revision = owner.save({"endpoint": TARGET["endpoint"], "endpoint_scope": "external",
        "model": "fixture", "timeout_seconds": 120, "api_key": "synthetic-model-only"},
        actor_id="fixture-admin")["configuration_revision"]
    request = {"expected_revision": revision, "actor_id": "fixture-admin", "operation_id": "failed-test"}
    attempts = refuse_start(monkeypatch, RuntimeError("effect-before thread start failure"))
    status, body = http.dispatch("POST", ROOT + "/test", request, role="gateway")
    assert (status, body["error"]["code"]) == (503, "owner_unavailable")
    failed = owner.verification_operation(request["operation_id"])
    assert failed["state"] == "failed"
    assert owner.detail()["verification"]["state"] == "failed"
    assert_guard_reusable_once(service)

    def passive_reads(current_owner, current_http):
        for _ in range(2):
            status, replay = current_http.dispatch("POST", ROOT + "/test", request, role="gateway")
            assert status == 202 and replay["verification"] == failed
            assert current_http.dispatch("GET", ROOT, None, role="gateway")[0] == 200
            assert current_http.dispatch("GET", ROOT + "/status", None, role="gateway")[0] == 200
            assert current_owner.verification_operation(request["operation_id"]) == failed
            assert attempts == ["dsh-model-verification"]
            assert (external.tasks, external.prompts, external.probes) == (0, 0, 0)

    passive_reads(owner, http)
    # Reopen the real SQLite owner and rebuild Service/HTTP; reads do not retry.
    cold_owner, cold_service, cold_http = construct()
    assert cold_owner.verification_operation(request["operation_id"]) == failed
    passive_reads(cold_owner, cold_http)
    assert_guard_reusable_once(cold_service)
    service.close()
    cold_service.close()
    assert external.closes == 2


class ManagedIO(ExternalIO):
    def start(self):
        pass

    def activate(self, revision):
        self.active_model_revision = revision.revision

    def deactivate(self):
        self.active_model_revision = None


def launch(service, operation):
    with service.management_guard():
        service.start_management_task(operation)


def assert_management_busy(service):
    with pytest.raises(RuntimeErrorResponse) as busy:
        with service.management_guard():
            pytest.fail("A running task released another owner's guard")
    assert busy.value.code == "runtime_busy"


@pytest.mark.parametrize("fails", [False, True])
def test_task_completion_and_exception_release_exactly_once(monkeypatch, fails):
    from types import SimpleNamespace
    from tests.test_dsh_runtime_service import input_for
    external = ManagedIO()
    service = RuntimeService(external, verify_profile=lambda: "a" * 64)
    entered, release, errored = threading.Event(), threading.Event(), threading.Event()
    failure, errors = RuntimeError("controlled task failure"), []

    def hook(args):
        errors.append(args.exc_value)
        errored.set()

    monkeypatch.setattr(threading, "excepthook", hook)

    def operation():
        external.tasks += 1
        service.deactivate()
        entered.set()
        release.wait()
        service.activate(SimpleNamespace(revision="controlled"))
        if fails:
            raise failure

    try:
        with service.management_guard():
            service.start_management_task(operation)
            with pytest.raises(RuntimeError):
                service.start_management_task(external.task)
        assert entered.wait(2)
        assert_management_busy(service)
        with pytest.raises(RuntimeErrorResponse) as busy:
            service.submit("native-no-prompt", input_for(service))
        assert busy.value.code == "runtime_busy"
        assert not service.drain(0)
        release.set()
        assert service.drain(2)
        assert errors == ([failure] if fails else [])
        assert errored.is_set() is fails
        assert_guard_reusable_once(service)
        assert (external.tasks, external.prompts, external.probes) == (1, 0, 0)
    finally:
        release.set()
        service.close()


def test_shutdown_wins_before_guard_transfer():
    external = ManagedIO()
    service = RuntimeService(external, verify_profile=lambda: "a" * 64)
    with service.management_guard():
        service.begin_shutdown()
        with pytest.raises(RuntimeErrorResponse) as refused:
            service.start_management_task(external.task)
        assert (refused.value.status, refused.value.code) == (503, "runtime_unavailable")
    assert service.drain(0)
    assert external.tasks == 0
    service.close()


def test_late_original_guard_finally_cannot_release_successor():
    service = RuntimeService(ManagedIO(), verify_profile=lambda: "a" * 64)
    first_done, second_entered, release_second = threading.Event(), threading.Event(), threading.Event()

    def second_operation():
        second_entered.set()
        release_second.wait()

    successor = threading.Thread(target=lambda: launch(service, second_operation), name="test-successor")
    try:
        with service.management_guard():
            service.start_management_task(first_done.set)
            assert first_done.wait(2) and service.drain(2)
            successor.start()
            assert second_entered.wait(2)
            # The first guard is still unwinding after the successor took over.
        assert_management_busy(service)
        assert not service.drain(0)
        release_second.set()
        successor.join(2)
        assert not successor.is_alive() and service.drain(2)
        assert_guard_reusable_once(service)
    finally:
        release_second.set()
        if successor.ident is not None:
            successor.join(2)
        service.close()


@pytest.fixture
def management_tails(monkeypatch):
    """Keep actual Threads alive after target/finally completed, using an OS seam."""
    import queue
    original_run = threading.Thread.run
    entered, release, threads = queue.Queue(), threading.Event(), []

    def run(thread):
        original_run(thread)
        if thread.name == "dsh-model-verification":
            threads.append(thread)
            entered.put(thread)
            release.wait()

    monkeypatch.setattr(threading.Thread, "run", run)
    try:
        yield entered, release
    finally:
        release.set()
        for thread in threads:
            thread.join(2)
            assert not thread.is_alive()


def test_close_timeout_keeps_all_owners_and_uses_one_six_second_budget(management_tails):
    import time
    entered, release = management_tails
    service = RuntimeService(ManagedIO(), verify_profile=lambda: "a" * 64)
    threads = []
    for _ in range(2):
        launch(service, lambda: None)
        threads.append(entered.get(timeout=2))
    assert all(thread.is_alive() for thread in threads)
    assert not service.drain(0)  # Operation finished, but both real Threads live.
    started = time.monotonic()
    try:
        assert service.close() is False
        assert 5 <= time.monotonic() - started < 8
        # A false close must retain ownership, even though both tokens released.
        assert not service.drain(0)
    finally:
        release.set()
    assert service.drain(2)
    assert service.close() is None


def test_adapter_time_consumes_same_close_budget(monkeypatch, management_tails):
    from apps.aiops_dsh_runtime import admission as module
    import time
    entered, release = management_tails
    now = [100.0]
    monkeypatch.setattr(module, "monotonic", lambda: now[0])
    from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations
    operations = LifecycleOperations(clock=lambda: now[0])

    class External(ManagedIO):
        def close(self):
            super().close()
            now[0] += 6

    service = RuntimeService(External(), verify_profile=lambda: "a" * 64, operations=operations)
    launch(service, lambda: None)
    entered.get(timeout=2)
    started = time.monotonic()
    try:
        assert service.close() is False
        assert time.monotonic() - started < 1
        assert not service.drain(0)
    finally:
        release.set()
    assert service.drain(2)


def test_adapter_close_error_still_waits_for_management_task():
    operation_entered, release, closing, returned = (threading.Event() for _ in range(4))
    failure, errors = RuntimeError("adapter close failed"), []

    class External(ManagedIO):
        def close(self):
            closing.set()
            raise failure

    service = RuntimeService(External(), verify_profile=lambda: "a" * 64)

    def operation():
        operation_entered.set()
        release.wait()

    def close():
        try:
            service.close()
        except BaseException as exc:
            errors.append(exc)
        finally:
            returned.set()

    launch(service, operation)
    assert operation_entered.wait(2)
    closer = threading.Thread(target=close, name="test-close-error")
    closer.start()
    try:
        assert closing.wait(2)
        assert not returned.wait(0.05)
        assert not service.drain(0)
        release.set()
        assert returned.wait(2)
        closer.join(2)
        assert errors == [failure] and not closer.is_alive()
        assert service.drain(2)
    finally:
        release.set()
        closer.join(2)
        assert service.drain(2)


def test_management_thread_close_does_not_join_or_forget_itself():
    service = RuntimeService(ManagedIO(), verify_profile=lambda: "a" * 64)
    closed, results = threading.Event(), []

    def operation():
        results.append(service.close())
        closed.set()

    launch(service, operation)
    assert closed.wait(2)
    assert service.drain(2)
    assert results == [False]
    assert service.close() is None


@pytest.mark.parametrize("probe_fails", [False, True])
def test_http_task_finishes_durably_without_duplicate_probe(tmp_path, probe_fails):
    from aiops.contracts.dsh_model_provider import VerificationResult
    entered, release = threading.Event(), threading.Event()

    class External(ManagedIO):
        def probe(self, *args):
            self.probes += 1
            entered.set()
            release.wait()
            if probe_fails:
                raise RuntimeError("controlled probe failure")
            return VerificationResult.succeeded(latency_ms=1, provider_summary="controlled in-process result")

    key, external = tmp_path / "synthetic-key", External()
    key.write_bytes(b"k" * 32)
    db_path = tmp_path / "provider.db"
    owner = build_test_model_provider(db_path, key, clock=lambda: 1700000000.0)
    service = RuntimeService(external, verify_profile=lambda: "a" * 64,
        model_provider=owner, image_receipts=ImageDeliveryReceipts(db_path))
    http = ModelProviderHTTPAdapter(owner, management_guard=service.management_guard,
        start_management_task=service.start_management_task, probe=external.probe,
        activate=service.activate, deactivate=service.deactivate,
        runtime_state=service.runtime_state, approved_targets=ApprovedModelTargets([TARGET]))
    revision = owner.save({"endpoint": TARGET["endpoint"], "endpoint_scope": "external",
        "model": "fixture", "timeout_seconds": 120, "api_key": "synthetic-model-only"},
        actor_id="fixture-admin")["configuration_revision"]
    request = {"expected_revision": revision, "actor_id": "fixture-admin", "operation_id": "test-m1"}
    try:
        assert http.dispatch("POST", ROOT + "/test", request, role="gateway")[0] == 202
        assert entered.wait(2)
        assert http.dispatch("POST", ROOT + "/test", request, role="gateway")[0] == 202
        assert_management_busy(service)
        assert not service.drain(0) and external.probes == 1
        release.set()
        assert service.drain(2)
        expected = "failed" if probe_fails else "verified"
        assert owner.verification_operation("test-m1")["state"] == expected
        cold = build_test_model_provider(db_path, key, clock=lambda: 1700000000.0)
        assert cold.verification_operation("test-m1")["state"] == expected
        assert http.dispatch("POST", ROOT + "/test", request, role="gateway")[1]["verification"]["state"] == expected
        assert http.dispatch("GET", ROOT + "/status", None, role="gateway")[0] == 200
        assert external.probes == 1 and external.prompts == 0
        assert_guard_reusable_once(service)
    finally:
        release.set()
        service.close()


def test_lifecycle_reports_unfinished_management_as_incomplete(monkeypatch, management_tails):
    import signal
    from apps.aiops_dsh_runtime import admission as module
    from apps.aiops_dsh_runtime.lifecycle import RuntimeLifecycle
    entered, release = management_tails
    now = [100.0]
    monkeypatch.setattr(module, "monotonic", lambda: now[0])
    from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations
    operations = LifecycleOperations(clock=lambda: now[0])

    class External(ManagedIO):
        def close(self):
            super().close()
            now[0] += 6

    class Server:
        def serve_forever(self, **kwargs): pass
        def server_close(self): pass
        def shutdown(self): pass

    service = RuntimeService(External(), verify_profile=lambda: "a" * 64, operations=operations)
    launch(service, lambda: None)
    entered.get(timeout=2)
    lifecycle = RuntimeLifecycle(service, Server(), drain_seconds=0)
    lifecycle.request_stop()
    previous = signal.getsignal(signal.SIGTERM)
    try:
        assert lifecycle.run() == 1
        assert lifecycle.shutdown_failures == ["drain:incomplete", "sdk:incomplete"]
        assert signal.getsignal(signal.SIGTERM) is previous
        assert not service.drain(0)
    finally:
        release.set()
    assert service.drain(2)


def test_business_wait_cannot_overwrite_management_owner(monkeypatch, management_tails):
    from apps.aiops_dsh_runtime import admission as module
    from tests.test_dsh_runtime_service import Adapter, input_for
    entered, release = management_tails
    now = [100.0]
    monkeypatch.setattr(module, "monotonic", lambda: now[0])
    from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations
    operations = LifecycleOperations(clock=lambda: now[0])

    class External(Adapter):
        def close(self):
            super().close()
            now[0] += 6

    external = External()
    service = RuntimeService(external, verify_profile=lambda: "a" * 64)
    launch(service, lambda: None)
    entered.get(timeout=2)
    try:
        assert service.submit("native-1", input_for(service))[0] == 202
        assert service.close() is False
        assert not service.drain(0)
    finally:
        external.released.set()
        release.set()
    assert service.drain(2)
