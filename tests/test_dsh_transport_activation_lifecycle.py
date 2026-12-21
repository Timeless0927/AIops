"""Real Native Execution assembly; only external bytes/start/client are controlled."""
from contextlib import contextmanager
import http.client
import json
import os
from queue import Empty, Queue
import threading
import time
from types import SimpleNamespace

import pytest

from dsh_transport_io import OwnedTransportIO
from aiops.contracts.dsh_model_provider import ProviderRevision
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_transport import ModelTransport, ModelTransportError
from apps.aiops_dsh_runtime.native_history import NativeHistoryError
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshRuntimeError, DshSdkAdapter
from apps.aiops_dsh_runtime.tool_gate import ToolCallGate
from apps.aiops_dsh_runtime.tool_proxy import ToolProxy, TOOL_NOTIFICATION

KEY = 't1c-parent-only-synthetic-key'
OK = (b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n'
      b'Content-Length: 11\r\nConnection: close\r\n\r\n{"ok":true}')


class Subscription:
    """External client subscription: real queue, externally witnessed consumer."""
    def __init__(self):
        self.queue = Queue()
        # Invalid request has no requestId: no gate admission or callback.
        self.queue.put(SimpleNamespace(method=TOOL_NOTIFICATION, payload={}))
        self.drained, self.closed = threading.Event(), threading.Event()
        self.consumers = set()

    def drain(self, receive):
        self.consumers.add(threading.current_thread())
        while not self.closed.is_set():
            try:
                frame = self.queue.get_nowait()
            except Empty:
                return
            receive(frame)
            self.drained.set()

    def close(self):
        self.closed.set()


class Client:
    def __init__(self, evidence):
        self.evidence = evidence
        self.subscriptions = []

    def start(self):
        self.evidence.boundary('client_start')

    def subscribe_notifications(self, predicate):
        self.evidence.boundary('subscribe')
        assert predicate(SimpleNamespace(method=TOOL_NOTIFICATION))
        subscription = Subscription()
        self.subscriptions.append(subscription)
        return subscription


class Harness:
    def __init__(self, evidence, kwargs):
        self.evidence, self.kwargs = evidence, kwargs
        self.client = Client(evidence)
        self.starts = self.closes = 0

    def start(self):
        self.starts += 1
        self.evidence.boundary('sdk_start')

    def close(self):
        self.closes += 1


class ExternalEvidence:
    def __init__(self, boundary):
        self.selected = boundary
        self.entered, self.release = threading.Event(), threading.Event()
        self.closed_observed = threading.Event()
        self.sdk, self.transports, self.harnesses = [], [], []
        self.socket_closes, self.workers, self.callbacks = [], [], []

    def boundary(self, name):
        if name == self.selected:
            self.entered.set()
            assert self.release.wait(8), 'external boundary was not released'

    def call(self, *args, **kwargs):
        self.callbacks.append((args, kwargs))
        raise AssertionError('tool callback must never be called')


@contextmanager
def assembly(tmp_path, *, boundary=None, resolver=None):
    """Build real owners through existing assembly seams; never replace owners."""
    before = set(threading.enumerate())
    evidence, io = ExternalEvidence(boundary), OwnedTransportIO()
    original_socket = io.socket

    def socket(family, kind):
        resource = original_socket(family, kind)
        close = resource.close

        def close_bytes():
            evidence.socket_closes.append(resource)
            return close()
        resource.close = close_bytes
        return resource

    io.socket = socket
    value = ProviderRevision('t1c-owned', 'http://t1c.model.svc:49152/v1',
                             'cluster_internal', 'approved-model', 10, KEY)
    targets = ApprovedModelTargets([dict(endpoint=value.endpoint,
        endpoint_scope=value.endpoint_scope, protocol='openai-completions')])
    binary = tmp_path / 'dsh-text-only'
    binary.write_text('T1-C owned text; never execute\n')
    config = DshRuntimeConfig(dsh_home=tmp_path / 'home', workspace=tmp_path / 'work',
                             runtime_dir=tmp_path / 'runtime', dsh_bin=binary)
    proxy = ToolProxy(ToolCallGate(request_id_factory=lambda: 'a' * 32), evidence,
        response_dir=tmp_path / 'tool' / 'responses', runtime_epoch=lambda: 't1c-epoch',
        stop_timeout=.2)

    def sdk(config):
        def factory(**kwargs):
            harness = Harness(evidence, kwargs)
            evidence.harnesses.append(harness)
            return harness
        result = DshSdkAdapter(config, harness_factory=factory,
                               version_provider=lambda name: '0.2.1rc2')
        evidence.sdk.append(result)
        return result

    def transport(revision, approved, **kwargs):
        def start(worker):
            evidence.workers.append(worker)
            worker.start()
        result = ModelTransport(revision, approved, socket_io=io,
            resolver=resolver or (lambda host, port: ['127.0.0.1']), start_thread=start,
            **kwargs)
        evidence.transports.append(result)
        return result

    proxies = []
    def proxy_factory(identity):
        value = ToolProxy(ToolCallGate(request_id_factory=lambda: 'a' * 32), evidence,
            response_dir=tmp_path / identity['child_generation'] / 'responses',
            runtime_epoch=lambda: identity['runtime_epoch'], stop_timeout=.2)
        proxies.append(value)
        return value
    parent = NativeModelRuntime(config, targets, transport_factory=transport,
                                sdk_factory=sdk, tool_proxy_factory=proxy_factory)
    evidence.proxies = proxies
    try:
        yield parent, proxy, value, io, evidence
    finally:
        evidence.release.set()
        parent.close()
        io.close()
        subscriptions = [s for h in evidence.harnesses for s in h.client.subscriptions]
        workers = ((set(threading.enumerate()) - before) | set(evidence.workers)
                   | {t for s in subscriptions for t in s.consumers} | io.threads)
        workers.discard(threading.current_thread())
        for worker in workers:
            worker.join(3)
        assert not [worker.name for worker in workers if worker.is_alive()]
        assert not evidence.callbacks
        io.assert_released()
        capture(tmp_path / 'teardown.json', parent, proxy, evidence)


def request(io, transport):
    body = b'{"model":"approved-model","messages":[]}'
    authority = transport.base_url.split('/')[2]
    return io.enqueue((f'POST /v1/chat/completions HTTP/1.1\r\nHost: {authority}\r\n'
        f'Authorization: Bearer {transport.marker}\r\nContent-Type: application/json\r\n'
        f'Content-Length: {len(body)}\r\n\r\n').encode() + body)


def history_canary(sdk):
    directory = sdk.config.resolved_runtime_dir / 'native-history' / 'requests'
    assert directory.is_dir()
    path = directory / 'request-t1c.json'
    path.write_text('owned cleanup witness')
    return path


def capture(path, parent, proxy, evidence, **observed):
    """Capture public observations and real OS/thread witnesses at this moment."""
    descriptors = {}
    for number in os.listdir('/dev/fd'):
        try:
            stat = os.fstat(int(number))
            descriptors[number] = [stat.st_dev, stat.st_ino, stat.st_mode]
        except OSError:
            continue
    path.write_text(json.dumps(dict(observed, monotonic=time.monotonic(),
        active_model_revision=parent.active_model_revision, proxy_state=proxy.state,
        proxy_metrics=proxy.metrics(), sdk_ids=[id(s) for s in evidence.sdk],
        transport_ids=[id(t) for t in evidence.transports],
        harness_closes=[h.closes for h in evidence.harnesses],
        callbacks=len(evidence.callbacks), descriptors=descriptors,
        threads=[dict(name=t.name, ident=t.ident, alive=t.is_alive(),
                      timer=isinstance(t, threading.Timer)) for t in threading.enumerate()]), indent=2))


def assert_detached(proxy, subscriptions):
    assert proxy.state == 'stopped'
    for subscription in subscriptions:
        assert subscription.closed.is_set()
        for consumer in subscription.consumers:
            assert isinstance(consumer, threading.Thread)
            assert consumer.name == 'dsh-tool-consumer'
            consumer.join(2)
            assert not consumer.is_alive()
    assert proxy.metrics()['consumer_exits'] == 0


def test_activation_attaches_real_proxy_to_real_sdk_client(tmp_path):
    with assembly(tmp_path) as (parent, proxy, value, io, evidence):
        parent.activate(value)
        assert not evidence.transports and not evidence.proxies
        parent.prepare_input({'native_id': 'native', 'operation_id': 'input', 'runtime_epoch': 'epoch',
            'child_generation': 'child', 'capacity_class': 'interactive', 'model_revision': value.revision,
            'profile_digest': 'a' * 64, 'request_digest': 'b' * 64})
        proxy = evidence.proxies[0]
        sdk, transport, harness = evidence.sdk[-1], evidence.transports[0], evidence.harnesses[-1]
        assert sdk.client is harness.client
        assert sdk.config.base_url == transport.base_url
        assert sdk.config.api_key == transport.marker and transport.marker != KEY
        assert harness.kwargs['env']['AIOPS_MODEL_API_KEY'] == transport.marker
        assert KEY not in repr(harness.kwargs)
        assert parent.active_model_revision == value.revision and harness.starts == 1
        subscription, = harness.client.subscriptions
        assert subscription.drained.wait(2) and subscription.consumers
        assert not subscription.closed.is_set() and proxy.state == 'alive'
        assert all(t.is_alive() for t in subscription.consumers)
        capture(tmp_path / 'active.json', parent, proxy, evidence, drained=True,
                consumer_idents=[t.ident for t in subscription.consumers])
        patches = [p.read_text() for p in sdk.config.extra_patches]
        assert any('tool_proxy.js' in patch for patch in patches)
        assert (sdk.config.resolved_runtime_dir / 'dsh-clean-env').is_file()
        canary = history_canary(sdk)
        io.plan(OK)
        peer = request(io, transport)
        response = http.client.HTTPResponse(peer)
        try:
            peer.settimeout(2)
            response.begin()
            assert response.status == 200 and response.read() == b'{"ok":true}'
            assert transport.wait_for_results(1) and transport.diagnostics()['complete'] == 1
            upstream, = io.connections
            raw = upstream[0].output
            assert b'Authorization: Bearer ' + KEY.encode() in raw
            assert transport.marker.encode() not in raw
            assert KEY.encode() not in peer.output and b'{"ok":true}' in peer.server_connection.output
        finally:
            response.close()
            peer.close()
        parent.close()
        assert parent.active_model_revision is None and not canary.exists()
        assert_detached(proxy, [subscription])
        assert harness.closes == 1 and io.listener.closed.is_set()
        assert len(evidence.sdk) == 2 and len(evidence.transports) == 1
        capture(tmp_path / 'closed.json', parent, proxy, evidence,
                subscription_closed=subscription.closed.is_set(), history_removed=not canary.exists())


@pytest.mark.parametrize('boundary', ['sdk_start', 'subscribe'])
def test_close_racing_external_sdk_start_or_subscribe_never_publishes_activation(tmp_path, boundary):
    with assembly(tmp_path, boundary=boundary) as (parent, proxy, value, io, evidence):
        activation, closing = [], []

        def invoke(action, outcomes):
            try:
                outcomes.append(action())
            except BaseException as error:
                outcomes.append(error)

        activator = threading.Thread(target=invoke, args=(lambda: parent.activate(value), activation))
        closer = threading.Thread(target=invoke, args=(parent.close, closing))
        activator.start()
        try:
            assert evidence.entered.wait(2)
            canary = history_canary(evidence.sdk[0])
            closer.start()
            deadline = time.monotonic() + 2
            while not evidence.closed_observed.is_set() and time.monotonic() < deadline:
                try:
                    parent.query('t1c-never-native', timeout_seconds=.01)
                except (DshRuntimeError, NativeHistoryError) as error:
                    if error.code == 'runtime_closed':
                        evidence.closed_observed.set()
                    else:
                        assert error.code == 'runtime_unavailable'
                else:
                    raise AssertionError('switching query unexpectedly reached native history')
            assert evidence.closed_observed.is_set(), 'public runtime_closed was not observed'
            assert parent.active_model_revision is None
            assert activator.is_alive() and closer.is_alive()
            capture(tmp_path / 'closed-observed.json', parent, proxy, evidence,
                    boundary=boundary, public_runtime_closed=True, external_released=False,
                    activator_ident=activator.ident, closer_ident=closer.ident)
            evidence.release.set()
            activator.join(3)
            closer.join(3)
            assert not activator.is_alive() and not closer.is_alive()
            assert len(activation) == 1 and isinstance(activation[0], DshRuntimeError)
            assert activation[0].code == 'runtime_closed' and closing == [None]
            assert parent.active_model_revision is None and not canary.exists()
            harness, = evidence.harnesses
            assert len(harness.client.subscriptions) == (boundary == 'subscribe')
            assert_detached(proxy, harness.client.subscriptions)
            assert harness.closes == 1
            retry_canary = history_canary(evidence.sdk[0])
            listener_attempts = evidence.socket_closes.count(io.listener)
            parent.close()
            assert not retry_canary.exists() and harness.closes == 1
            assert evidence.socket_closes.count(io.listener) > listener_attempts
            assert len(evidence.sdk) == len(evidence.transports) == len(evidence.harnesses) == 1
            capture(tmp_path / 'race-joined.json', parent, proxy, evidence,
                    activation_error=activation[0].code, close_returned=closing == [None],
                    late_subscriptions=len(harness.client.subscriptions), history_removed=not retry_canary.exists(),
                    listener_attempts=evidence.socket_closes.count(io.listener))
        finally:
            evidence.release.set()
            activator.join(3)
            if closer.ident is not None:
                closer.join(3)
            assert not activator.is_alive() and not closer.is_alive()


def test_transport_cleanup_failure_stays_visible_after_real_proxy_detach(tmp_path):
    entered, release = threading.Event(), threading.Event()
    resolvers = []

    def resolve(host, port):
        resolvers.append(threading.current_thread())
        entered.set()
        assert release.wait(8)
        return ['127.0.0.1']

    try:
        with assembly(tmp_path, resolver=resolve) as (parent, proxy, value, io, evidence):
            try:
                parent.activate(value)
                harness, = evidence.harnesses
                subscription, = harness.client.subscriptions
                assert subscription.drained.wait(2)
                transport, = evidence.transports
                peer = request(io, transport)
                assert entered.wait(2) and len(resolvers) == 1 and resolvers[0].is_alive()
                for attempt in range(2):
                    canary = history_canary(evidence.sdk[0])
                    listener_attempts = evidence.socket_closes.count(io.listener)
                    with pytest.raises(ModelTransportError) as error:
                        parent.close()
                    assert (error.value.code, error.value.status) == ('model_transport_close_incomplete', 503)
                    assert resolvers[0].is_alive() and not release.is_set()
                    assert_detached(proxy, [subscription])
                    assert harness.closes == 1 and not canary.exists()
                    assert evidence.socket_closes.count(io.listener) > listener_attempts
                    assert parent.active_model_revision is None
                    with pytest.raises(DshRuntimeError) as closed:
                        parent.activate(value)
                    assert closed.value.code == 'runtime_closed'
                    assert len(evidence.sdk) == len(evidence.transports) == len(evidence.harnesses) == 1
                    capture(tmp_path / f'incomplete-{attempt}.json', parent, proxy, evidence,
                            close_error=error.value.code, resolver_ident=resolvers[0].ident,
                            resolver_alive=resolvers[0].is_alive(), external_released=release.is_set(),
                            subscription_closed=subscription.closed.is_set(), history_removed=not canary.exists(),
                            listener_attempts=evidence.socket_closes.count(io.listener))
            finally:
                # Release only after the public incomplete and same-resource assertions.
                release.set()
                for worker in resolvers:
                    worker.join(3)
                    assert not worker.is_alive()
                parent.close()
            peer.close()
            assert io.listener.closed.is_set() and not io.connections
    finally:
        release.set()
        for worker in resolvers:
            worker.join(3)
            assert not worker.is_alive()
