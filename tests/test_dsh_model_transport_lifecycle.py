"""Public Parent Transport lifecycle through owned bytes and real workers."""
from contextlib import contextmanager
import http.client
import json
import threading
import time

import pytest

from dsh_transport_io import OwnedTransportIO
from aiops.contracts.dsh_model_provider import ProviderRevision
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_transport import ModelTransport, ModelTransportError

BODY = b'{"model":"owned-model","messages":[]}'
OK = b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}'


def launch(operation):
    errors = []
    def run():
        try:
            operation()
        except BaseException as error:
            errors.append(error)
    worker = threading.Thread(target=run)
    worker.start()
    return worker, errors


def joined(worker):
    worker.join(3)
    assert not worker.is_alive()


def incomplete(transport, seconds=.03):
    with pytest.raises(ModelTransportError) as caught:
        transport.close(timeout_seconds=seconds)
    assert caught.value.code == 'model_transport_close_incomplete'
    assert caught.value.status == 503
    return caught.value


class Starts:
    def __init__(self, kind=None, phase=None):
        self.kind, self.phase = kind, phase
        self.entered, self.release = threading.Event(), threading.Event()
        self.error = LookupError('owned start failure')
        self.workers, self.started = [], []
        self.target = None

    def __call__(self, worker):
        self.workers.append(worker)
        name = 'timer' if isinstance(worker, threading.Timer) else worker.name.rsplit('-', 1)[-1]
        selected = self.target is None and name == self.kind
        if selected:
            self.target = worker
        if not selected or self.phase == 'after':
            self.deliver(worker)
        if selected:
            self.entered.set()
            assert self.release.wait(5)
            raise self.error

    def deliver(self, worker):
        # The external capability can complete a previously unknown attempt late.
        # Only the actual target finally can return its slot/DNS credit.
        worker.start()
        self.started.append(worker)


class Rig:
    def __init__(self, *, timeout=3, resolver=None, callback=None, starts=None):
        self.io = OwnedTransportIO()
        self.starts = starts or Starts()
        self.gates = [self.starts.release]
        revision = ProviderRevision('owned', 'http://owned.svc:49152/v1',
                                    'cluster_internal', 'owned-model', timeout, 'owned-key')
        self.targets = ApprovedModelTargets([{'endpoint': revision.endpoint,
            'endpoint_scope': revision.endpoint_scope, 'protocol': 'openai-completions'}])
        self.revision = revision
        self.transport = ModelTransport(revision, self.targets, socket_io=self.io,
            resolver=resolver or (lambda host, port: ['127.0.0.1']),
            on_result=callback, start_thread=self.starts)

    def send(self, *, body=BODY, eof=True):
        transport = self.transport
        wire = (f'POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:49151\r\n'
                f'Authorization: Bearer {transport.marker}\r\nContent-Type: application/json\r\n'
                f'Content-Length: {len(BODY)}\r\n\r\n').encode() + body
        wire = wire.replace(b'127.0.0.1:49151', transport.base_url.split('/')[2].encode())
        return self.io.enqueue(wire, eof=eof)

    def cleanup(self):
        for gate in self.gates:
            gate.set()
        self.io.close()
        workers = set(self.starts.started) | self.io.threads
        workers.discard(threading.current_thread())
        for worker in workers:
            joined(worker)
        assert self.transport.close() is None
        self.io.assert_released()


@contextmanager
def rig(**kwargs):
    item = Rig(**kwargs)
    try:
        yield item
    finally:
        item.cleanup()


def response(peer):
    peer.settimeout(2)
    stream = http.client.HTTPResponse(peer)
    try:
        stream.begin()
        return stream.status, stream.read()
    finally:
        stream.close()
        peer.close()


# Before-effect attempts remain unknown until this external capability delivers
# the same real Thread late. Production then observes a real exit and returns
# credit only from its target finally. The permanently undelivered DNS variant
# is destructive and remains in the separately archived public helper.
@pytest.mark.parametrize('kind,phase', [(kind, phase)
    for kind in ('transport', 'request', 'timer', 'dns') for phase in ('before', 'after')])
def test_start_failure_retains_real_threads_before_and_after_effect(kind, phase):
    starts = Starts(kind, phase)
    dns_entered, dns_release = threading.Event(), threading.Event()
    def resolver(host, port):
        dns_entered.set()
        assert dns_release.wait(5)
        return ['127.0.0.1']
    with rig(starts=starts, resolver=resolver) as item:
        item.gates.append(dns_release)
        caller = None
        if kind == 'transport':
            caller, errors = launch(item.transport.start)
        else:
            item.transport.start()
            item.io.plan(OK[:-1], eof=False)
            item.send()
        assert starts.entered.wait(2)
        assert starts.target is not None
        if phase == 'after' and kind in ('dns', 'request'):
            assert dns_entered.wait(1) and starts.target.is_alive()
        incomplete(item.transport)
        incomplete(item.transport, 0)
        if phase == 'before':
            assert starts.target not in starts.started  # External no-effect fact only.
        elif kind == 'dns':
            assert dns_entered.wait(1) and starts.target.is_alive()
        starts.release.set()
        if caller is not None:
            joined(caller)
            assert errors == [starts.error]
        dns_release.set()
        for worker in tuple(starts.started):
            joined(worker)
        if phase == 'before':
            incomplete(item.transport)
            starts.deliver(starts.target)  # Complete that attempt, never replace it.
            joined(starts.target)
            assert not item.io.connections
        assert item.transport.close() is None
        before = len(starts.workers)
        with pytest.raises(ModelTransportError, match='model_transport_closed'):
            item.transport.start()
        assert len(starts.workers) == before


def test_accept_deadline_owns_timer_before_request_can_start():
    starts = Starts('request', 'after')
    expired, callback_release = threading.Event(), threading.Event()
    callback_workers = []
    def observe(reason):
        callback_workers.append(threading.current_thread())
        expired.set()
        assert callback_release.wait(4)
    with rig(timeout=.12, starts=starts, callback=observe) as item:
        item.gates.append(callback_release)
        item.transport.start()
        plan = item.io.plan(OK[:-1], eof=False)
        item.send()
        assert starts.entered.wait(1) and plan.connected.wait(1)
        assert expired.wait(1)
        assert isinstance(callback_workers[0], threading.Timer)
        assert callback_workers[0].is_alive()
        incomplete(item.transport)
        callback_release.set()
        starts.release.set()
        for worker in tuple(starts.started):
            joined(worker)
        assert item.transport.close() is None


def test_resolver_timeout_keeps_live_worker_and_dns_credit():
    entered, release = threading.Event(), threading.Event()
    workers, results = [], []
    def resolver(host, port):
        workers.append(threading.current_thread())
        entered.set()
        assert release.wait(4)
        return ['127.0.0.1']
    with rig(timeout=.12, resolver=resolver, callback=results.append) as item:
        item.gates.append(release)
        item.transport.start()
        item.send()
        assert entered.wait(1)
        assert item.transport.wait_for_results(1)
        assert results == ['timeout'] and workers[0].is_alive()
        incomplete(item.transport, 0)
        incomplete(item.transport)
        assert not item.io.connections
        release.set()
        joined(workers[0])
        for worker in tuple(item.starts.started):
            joined(worker)
        assert item.transport.close() is None
    with rig() as fresh:
        fresh.transport.start()
        fresh.io.plan(OK)
        assert response(fresh.send()) == (200, b'{}')


def test_close_uses_one_deadline_for_all_real_workers(tmp_path):
    barrier, release = threading.Barrier(5), threading.Event()
    workers = []
    def resolver(host, port):
        workers.append(threading.current_thread())
        barrier.wait(3)
        assert release.wait(4)
        return ['127.0.0.1']
    with rig(resolver=resolver) as item:
        item.gates.append(release)
        item.transport.start()
        for unused in range(4):
            item.send()
        barrier.wait(3)
        assert len(workers) == 4 and all(worker.is_alive() for worker in workers)
        started = time.monotonic()
        incomplete(item.transport, .08)
        elapsed = time.monotonic() - started
        (tmp_path / 'deadline.json').write_text(json.dumps({'budget': .08,
            'elapsed': elapsed, 'workers_entered': len(workers), 'all_alive': all(w.is_alive() for w in workers)}))
        assert elapsed < .23
        incomplete(item.transport, 0)
        release.set()
        for worker in workers:
            joined(worker)


def test_partial_cleanup_and_concurrent_close_retry_same_resources():
    with rig() as item:
        item.transport.start()
        listener = item.io.listener
        original = listener.close
        entered, release, fail = threading.Event(), threading.Event(), threading.Event()
        item.gates.append(release)
        fail.set()
        attempts, active, maximum = [], 0, 0
        lock = threading.Lock()
        failure = LookupError('owned listener cleanup')
        def close():
            nonlocal active, maximum
            with lock:
                attempts.append(listener)
                active += 1
                maximum = max(maximum, active)
            try:
                entered.set()
                assert release.wait(3)
                if fail.is_set():
                    raise failure
                original()
            finally:
                with lock:
                    active -= 1
        listener.close = close
        first, errors1 = launch(item.transport.close)
        assert entered.wait(1)
        second, errors2 = launch(item.transport.close)
        incomplete(item.transport, .01)  # Bounded serialization wait, same resource.
        release.set()
        joined(first)
        joined(second)
        assert len(errors1) == len(errors2) == 1
        assert all(isinstance(e, ModelTransportError) for e in errors1 + errors2)
        assert maximum == 1 and len(attempts) == 2
        fail.clear()
        assert item.transport.close() is None
        assert len(attempts) == 3 and all(s is listener for s in attempts)
        listener.close = original

    with rig() as item:
        item.transport.start()
        peer = item.send(body=b'{', eof=False)
        target = peer.server_connection
        assert target.waiting.wait(1)
        original = target.close
        fail = threading.Event()
        fail.set()
        attempts = []
        def close():
            attempts.append(target)
            if fail.is_set():
                raise LookupError('owned accepted-socket cleanup')
            original()
        target.close = close
        try:
            incomplete(item.transport)
            before = len(attempts)
            assert before > 0
            fail.clear()
            assert item.transport.close() is None
            assert len(attempts) > before and all(s is target for s in attempts)
        finally:
            fail.clear()
            target.close = original


@pytest.mark.parametrize('mode', ['exception', 'base_exception', 'request_gate', 'timer_gate'])
def test_callback_failure_never_certifies_worker_exit_or_skips_cleanup(mode):
    entered, release = threading.Event(), threading.Event()
    observed, workers = [], []
    class CallbackAbort(BaseException):
        pass
    def observe(reason):
        workers.append(threading.current_thread())
        observed.append(reason)
        entered.set()
        if mode == 'exception':
            raise LookupError('owned callback')
        if mode == 'base_exception':
            raise CallbackAbort('owned callback')
        assert release.wait(4)
    with rig(timeout=.12 if mode == 'timer_gate' else 3, callback=observe) as item:
        item.gates.append(release)
        item.transport.start()
        item.io.plan(OK[:-1] if mode == 'timer_gate' else OK, eof=mode != 'timer_gate')
        peer = item.send()
        assert entered.wait(1)
        if mode.endswith('gate'):
            assert workers[0].is_alive()
            incomplete(item.transport)
            assert not item.transport.wait_for_results(0)
            assert b'0\r\n\r\n' not in peer.output
            release.set()
            for worker in tuple(item.starts.started):
                joined(worker)
        else:
            assert response(peer) == (200, b'{}')
        assert item.transport.wait_for_results(1) and len(observed) == 1
        assert item.transport.close() is None


def test_real_parent_retains_transport_after_incomplete_close(tmp_path):
    from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
    from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshSdkAdapter
    release, entered = threading.Event(), threading.Event()
    def resolver(host, port):
        entered.set()
        assert release.wait(4)
        return ['127.0.0.1']
    with rig(resolver=resolver) as item:
        item.gates.append(release)
        transports, harnesses = [], []
        class Harness:
            def __init__(self):
                self.client = object()
                self.closes = 0
            def start(self):
                pass
            def close(self):
                self.closes += 1
        def sdk(config):
            def factory(**kwargs):
                value = Harness()
                harnesses.append(value)
                return value
            return DshSdkAdapter(config, harness_factory=factory, version_provider=lambda name: '0.2.1rc2')
        def transport(revision, targets, **kwargs):
            current = ModelTransport(revision, targets, socket_io=item.io,
                resolver=resolver, start_thread=item.starts, **kwargs)
            transports.append(current)
            item.transport = current
            return current
        config = DshRuntimeConfig(dsh_home=tmp_path/'home', workspace=tmp_path/'work',
                                  runtime_dir=tmp_path/'runtime', dsh_bin=tmp_path/'never-executed')
        parent = NativeModelRuntime(config, item.targets, transport_factory=transport, sdk_factory=sdk)
        try:
            parent.activate(item.revision)
            item.send()
            assert entered.wait(1)
            with pytest.raises(ModelTransportError, match='model_transport_close_incomplete'):
                parent.deactivate()
            with pytest.raises(RuntimeError, match='unresolved'):
                parent.activate(item.revision)
            with pytest.raises(ModelTransportError, match='model_transport_close_incomplete'):
                parent.close()
            assert len(transports) == len(harnesses) == 1
            assert harnesses[0].closes == 1  # Healthy SDK None keeps its accepted opaque semantics.
        finally:
            release.set()
            for worker in tuple(item.starts.started):
                joined(worker)
            parent.close()
        assert len(transports) == len(harnesses) == 1
