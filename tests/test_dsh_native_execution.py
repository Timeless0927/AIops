"""Public resource ownership behavior of the extracted resident execution."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations
from apps.aiops_dsh_runtime.native_execution import NativeExecution


@contextmanager
def execution(*, close_error=None):
    operations, events = LifecycleOperations(), []
    sdks, transports = [], []

    class Sdk:
        alive, client = True, object()
        quiesced = False

        def start(self):
            events.append("sdk-start")

        def close(self):
            events.append("sdk-close")
            if close_error:
                raise close_error
            self.quiesced = True

        def query(self, native_id, **kwargs):
            return {"native_id": native_id, "kind": kwargs.get("kind", "view")}

        def dispatch(self, native_id, content, *, action, **kwargs):
            events.append(("prompt", native_id, content, action, kwargs))
            return "ack"

        def wait(self, native_id, *, timeout_seconds=None):
            events.append(("wait", native_id, timeout_seconds))

    class Transport:
        def __init__(self, on_result):
            self.count = 0
            self.closed = False
            self.observe = on_result
            self.barrier = True

        def record(self, reason):
            self.count += 1
            self.observe(reason)

        def seal_turn(self):
            self.closed = True

        def sealed_results(self):
            return {"admission_closed": self.closed, "admitted": self.count, "pending": 0}

        def start(self):
            events.append("transport-start")

        def close(self):
            events.append("transport-close")

        def begin_turn(self, images, **kwargs):
            events.append(("begin-turn", images))

        def image_delivery(self):
            return {"state": "complete", "error_code": None}

        def wait_for_results(self, timeout_seconds):
            events.append(("parent-barrier", timeout_seconds))
            return self.barrier

    def sdk_factory(config):
        value = Sdk()
        sdks.append(value)
        return value

    def transport_factory(revision, targets, *, on_result):
        value = Transport(on_result)
        transports.append(value)
        return value

    proxy = SimpleNamespace(configure_turn=lambda *args: None, attach=lambda client: events.append("attach"),
                            detach=lambda: events.append("detach"))
    owner = NativeExecution(sdk_factory=sdk_factory, transport_factory=transport_factory,
        operations=operations, tool_proxy=lambda identity: proxy, check_open=lambda: None, check_available=lambda: None)
    try:
        with operations.scope(operations.deadline(3)):
            yield owner, events, sdks, transports
    finally:
        with operations.scope(operations.cleanup_deadline(3), cleanup=True):
            owner.cleanup()
        assert operations.settle(operations.cleanup_deadline(3))


def identity(operation="input-a", generation="child-a"):
    return {"native_id": "native", "operation_id": operation, "runtime_epoch": "epoch",
            "child_generation": generation, "capacity_class": "interactive", "model_revision": "revision",
            "profile_digest": "a" * 64, "request_digest": "b" * 64}


def test_each_input_owns_one_child_and_transport_and_late_observation_stays_with_original():
    with execution() as (owner, events, sdks, transports):
        owner.activate(SimpleNamespace(revision="revision", image_input_supported=True), "targets",
                       lambda transport, identity, proxy: "input-config", lambda: "history-config")
        assert owner.alive and owner.has_sdk and owner.active_model_revision == "revision"
        assert len(sdks) == 1 and not transports  # History starts without a business child.
        first, second = identity(), identity("input-b", "child-b")
        owner.prepare_input(first)
        owner.dispatch("native", "first", action="start", required_images=1)
        assert owner.parent_result(first) is None
        with pytest.raises(RuntimeError):
            owner.dispatch("native", "duplicate", action="continue")
        transports[0].record(None)
        assert owner.wait("native") is None
        assert ("wait", "native", 900.0) in events
        assert ("parent-barrier", 2) in events
        assert owner.parent_result(second) is None
        assert owner.parent_result(first) == {"identity": first, "admitted": 1, "settled": 1,
            "failed": 0, "pending": 0, "reason_code": None, "local_cancelled": 0, "admission_closed": True}
        assert owner.retire_input(first) is True
        owner.prepare_input(second)
        owner.dispatch("native", "second", action="continue")
        transports[0].record("authentication_failed")  # Late old callback cannot prove B.
        assert owner.parent_result(first) is None and owner.parent_result(second) is None
        transports[1].record(None)
        transports[1].barrier = False
        assert owner.parent_result(second) is None
        transports[1].barrier = True
        assert owner.parent_result(second)["reason_code"] is None
        assert owner.retire_input(second) is True
        assert len(sdks) == 3 and len(transports) == 2
        assert [event[3] for event in events if isinstance(event, tuple) and event[0] == "prompt"] == ["start", "continue"]


@pytest.mark.parametrize("failure", ["exception", "opaque_close", "late_parent"])
def test_failed_input_cleanup_keeps_original_owner_and_refuses_replacement(failure):
    error = LookupError("same SDK close error")
    with execution(close_error=error if failure == "exception" else None) as (owner, events, sdks, transports):
        owner.activate(SimpleNamespace(revision="revision", image_input_supported=False), None,
                       lambda transport, identity, proxy: "config", lambda: "history")
        first = identity()
        owner.prepare_input(first)
        owner.dispatch("native", "content", action="start")
        transports[0].record("model_redirect_rejected")
        assert owner.parent_result(first)["reason_code"] == "provider_rejected"
        if failure == "opaque_close":
            sdks[-1].close = lambda: None  # Opaque return without a lease/worker fence.
        if failure == "late_parent":
            transports[0].close = lambda: transports[0].record(None)
        with pytest.raises(BaseExceptionGroup if failure == "exception" else RuntimeError) as caught:
            owner.retire_input(first)
        if failure == "exception":
            assert caught.value.exceptions == (error,)
        with pytest.raises(RuntimeError):
            owner.prepare_input(identity("new", "new-child"))
        assert owner.parent_result(first)["identity"] == first
        assert len(sdks) == 2 and len(transports) == 1
        if failure != "late_parent":
            assert "transport-close" in events
        assert "detach" in events


@contextmanager
def stop_execution(tmp_path, transport_factory, on_cancel):
    import json
    import threading
    import time
    import traceback
    from apps.aiops_dsh_runtime.lifecycle_budget import Deadline
    from test_dsh_turn_budget import Clock, Timer
    operations, clock, timers, cancels = LifecycleOperations(), Clock(), [], []
    ident = identity()
    record = {}
    class Sdk:
        alive, quiesced, client = True, False, object()
        def start(self): pass
        def dispatch(self, *args, **kwargs): return 'ack'
        def close(self): self.quiesced = True
    class Proxy:
        def attach(self, client): pass
        def configure_turn(self, deadline, stop, received): assert received == ident
        def close_admission(self): pass
        def request_stop(self, reason):
            cancels.append((reason, operations.current_deadline()))
            on_cancel()
        def detach(self): pass
    def timer(interval, callback):
        value = Timer(clock, interval, callback); timers.append(value); return value
    owner = NativeExecution(sdk_factory=lambda _: Sdk(), transport_factory=transport_factory(operations),
        operations=operations, tool_proxy=lambda _: Proxy(), timer_factory=timer,
        check_open=lambda: None, check_available=lambda: None)
    root = Deadline.after(920, reserve=20)
    try:
        with operations.scope(root):
            owner.activate(SimpleNamespace(revision='revision', image_input_supported=False), None,
                lambda *args: None, lambda: None)
            owner.prepare_input(ident)
            owner.dispatch(ident['native_id'], 'input', action='start', execution_deadline=root)
        yield owner, ident, operations, clock, timers, cancels, record
    except BaseException:
        record['primary'] = traceback.format_exc()
        (tmp_path/'stop-trial.json').write_text(json.dumps(record, indent=2))
        raise
    finally:
        for value in timers: value.cancel(); value.join(3)
        try:
            with operations.scope(Deadline.after(3), cleanup=True):
                record['cleanup_errors'] = [repr(error) for error in owner.cleanup()]
            record['operations_settled'] = operations.settle(Deadline.after(1))
            record['timers_alive'] = [value.is_alive() for value in timers]
        except BaseException:
            record['cleanup_exception'] = traceback.format_exc()
            if 'primary' not in record: raise
        finally:
            (tmp_path/'stop-trial.json').write_text(json.dumps(record, indent=2))
        if 'primary' not in record:
            assert record['operations_settled'] and not any(record['timers_alive'])


def test_two_http_results_precede_native_cancel_without_waiting_for_io_or_observers(tmp_path):
    import http.client
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import suppress
    from apps.aiops_dsh_runtime.model_transport import ModelTransport
    from apps.aiops_dsh_runtime.lifecycle_budget import Deadline
    from test_dsh_model_transport import upstream, revision, targets, request
    upstream_release, observer_release, io_release, io_entered, cancelled = (threading.Event() for _ in range(5))
    changed = threading.Condition()
    entered, classified, results, windows, transports = [], [], [], [], []
    def stream(writer):
        with changed: entered.append(True); changed.notify_all()
        assert upstream_release.wait(8)
        writer.write(b'data: partial\n\n')  # Declared length is deliberately incomplete after native cancellation.
    def on_cancel():
        assert io_entered.wait(.5)
        upstream_release.set()
        with changed:
            assert changed.wait_for(lambda: len(classified) == 2, .5)
            assert classified == ['local_cancelled', 'local_cancelled']
        cancelled.set(); io_release.set()
    with upstream(headers={'Content-Type':'text/event-stream', 'Content-Length':'1024'}, stream=stream) as (port, calls):
        def factory(operations):
            class HeldIO(ModelTransport):
                def stop_turn(self):
                    deadline = operations.current_deadline()
                    windows.append(deadline.work_until); io_entered.set()
                    assert io_release.wait(deadline.remaining())
                    return super().stop_turn()
            def make(_revision, _targets, *, on_result):
                def observe(reason):
                    with changed: classified.append(reason); changed.notify_all()
                    assert observer_release.wait(8)
                    results.append(reason); on_result(reason)
                model = revision(port, timeout=10)
                transport = HeldIO(model, targets(model), operations=operations, on_result=observe,
                    resolver=lambda *_:['127.0.0.1'])
                transports.append(transport); return transport
            return make
        with stop_execution(tmp_path, factory, on_cancel) as (owner, ident, operations, clock, timers, cancels, record):
            transport = transports[0]
            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(request, transport) for _ in range(2)]
                try:
                    with changed: assert changed.wait_for(lambda: len(entered) == 2, 1)
                    clock.advance(600)
                    assert cancelled.wait(1), 'Cancel must see both fixed results before releasing the observer'
                    assert len(cancels) == 1 and cancels[0][0] == 'turn_budget_exhausted'
                    assert windows == [cancels[0][1].work_until]
                    assert results == [] and not observer_release.is_set()
                    assert transport.sealed_results() == {'admission_closed':True, 'admitted':2, 'pending':2}
                    assert owner.parent_result(ident) is None and owner.has_inputs
                    timers[0].join(3); assert not timers[0].is_alive()
                    with operations.scope(Deadline.after(.03), cleanup=True), pytest.raises(BaseExceptionGroup):
                        owner.retire_input(ident)
                    assert owner.has_inputs
                    record.update(classified=classified, pending=transport.sealed_results()['pending'], cancel_count=len(cancels))
                except BaseException:
                    import json, traceback
                    record['primary'] = traceback.format_exc()
                    (tmp_path/'stop-trial.json').write_text(json.dumps(record, indent=2))
                    raise
                finally:
                    upstream_release.set(); observer_release.set(); io_release.set()
                    for future in futures:
                        with suppress(http.client.HTTPException, OSError): future.result(timeout=2)
                assert transport.wait_for_results(1) and results == ['local_cancelled'] * 2 and len(calls) == 2


@pytest.mark.parametrize('failure_mode', ['error', 'deadline'])
def test_classification_gate_failure_forbids_native_cancel_and_retains_owner(tmp_path, failure_mode):
    import threading
    from apps.aiops_dsh_runtime.lifecycle_budget import Deadline, DeadlineExpired
    gate_entered = threading.Event()
    failure = OSError('classification gate rejected')
    def factory(operations):
        class Transport:
            def start(self): pass
            def close(self): pass
            def begin_turn(self, *args, **kwargs): self.closed = False
            def seal_turn(self): self.closed = True
            def classify_stop(self):
                self.seal_turn(); gate_entered.set()
                if failure_mode == 'error': raise failure
                budget = operations.current_deadline()
                threading.Event().wait(budget.remaining()); budget.check()
            def stop_turn(self): self.seal_turn()
            def wait_for_results(self, **kwargs): return False
        return lambda *args, **kwargs: Transport()
    with stop_execution(tmp_path, factory, lambda: None) as (owner, ident, operations, clock, timers, cancels, record):
        clock.advance(600); assert gate_entered.wait(1)
        timers[0].join(3); assert not timers[0].is_alive()
        assert cancels == [] and owner.has_inputs and owner.parent_result(ident) is None
        with operations.scope(Deadline.after(.1), cleanup=True), pytest.raises(BaseExceptionGroup) as caught:
            owner.retire_input(ident)
        expected = (lambda error: error is failure) if failure_mode == 'error' else (lambda error: isinstance(error, DeadlineExpired))
        assert caught.value.subgroup(expected) is not None
        assert owner.has_inputs and cancels == []
        record.update(gate_failure=failure_mode, retained=True, cancel_count=0)
