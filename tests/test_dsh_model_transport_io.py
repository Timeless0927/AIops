"""Public relay behavior through owned bytes, real threads, and real selectors."""
from contextlib import contextmanager
import http.client
import os
import selectors
import socket
import threading
from urllib.parse import urlsplit

import pytest

from dsh_transport_io import OwnedTransportIO


@pytest.fixture
def owned_io():
    before = set(threading.enumerate())
    adapter = OwnedTransportIO()
    try:
        yield adapter
    finally:
        adapter.close()
        workers = (set(threading.enumerate()) - before) | adapter.threads
        workers.discard(threading.current_thread())
        for worker in workers:
            worker.join(3)
        assert not [worker.name for worker in workers if worker.is_alive()]
        adapter.assert_released()


def test_owned_io_adapter_readiness_timeout_and_file_lifetime(owned_io):
    adapter = owned_io
    listener = adapter.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(('127.0.0.1', 0))
    listener.listen(5)
    selector_class = getattr(selectors, 'PollSelector', selectors.SelectSelector)
    with selector_class() as selector:
        selector.register(listener, selectors.EVENT_READ)
        assert not selector.select(0)
        peers = [adapter.enqueue(b'one'), adapter.enqueue(b'two')]
        assert selector.select(.1)
        first, _ = listener.accept()
        assert selector.select(0)
        second, _ = listener.accept()
        assert first is peers[0].server_connection and second is peers[1].server_connection
        assert not selector.select(0)
    descriptor = listener.fileno()
    listener.close()
    assert listener.fileno() == -1
    with pytest.raises(OSError):
        os.fstat(descriptor)

    connection, peer = adapter.pair()
    stream = connection.makefile('rb')
    results, line_done, fixed_done = [], threading.Event(), threading.Event()

    def read_segments():
        results.append(stream.readline())
        line_done.set()
        results.append(stream.read(3))
        fixed_done.set()
        results.append(stream.read1(2))
        results.append(stream.read())

    worker = threading.Thread(target=read_segments)
    worker.start()
    assert connection.waiting.wait(1) and worker.is_alive() and not results
    peer.sendall(b'ab\n')
    assert line_done.wait(1)
    peer.sendall(b'c')
    assert not fixed_done.wait(.02)
    peer.sendall(b'de')
    assert fixed_done.wait(1)
    peer.sendall(b'f')
    peer.shutdown(socket.SHUT_WR)
    worker.join(1)
    assert not worker.is_alive() and results == [b'ab\n', b'cde', b'f', b'']
    stream.close()

    connection, peer = adapter.pair()
    connection.settimeout(.03)
    stream = connection.makefile('rb', -1)
    with pytest.raises(TimeoutError):
        stream.read1(1)
    peer.sendall(b'late')
    with pytest.raises(OSError, match='timed out'):
        stream.read(1)
    stream.close()

    connection, peer = adapter.pair()
    stream = connection.makefile('rb')
    peer.sendall(b'remains')
    connection.close()
    assert not connection.released and stream.read1(7) == b'remains'
    peer.shutdown(socket.SHUT_WR)
    assert stream.read() == b''
    stream.close()
    assert connection.released

    connection, peer = adapter.pair()
    stream = connection.makefile('rb')
    result = []
    worker = threading.Thread(target=lambda: result.append(stream.read1(1)))
    worker.start()
    assert connection.waiting.wait(1)
    connection.shutdown(socket.SHUT_RD)
    worker.join(1)
    assert not worker.is_alive() and result == [b'']
    stream.close()


HOST = 'fixture.model.svc.cluster.local'
KEY = 'parent-synthetic-key'
BODY = b'{ "model": "approved-model", "messages": [], "stream": true }'
OK = b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{"ok":true}'


def make_transport(adapter, *, timeout=3, on_result=None, resolver=None, policy=None):
    from aiops.contracts.dsh_model_provider import ProviderRevision
    from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
    from apps.aiops_dsh_runtime.model_transport import ModelTransport
    value = ProviderRevision('revision-owned', f'http://{HOST}:49152/v1',
                             'cluster_internal', 'approved-model', timeout, KEY)
    approved = ApprovedModelTargets([{'endpoint': value.endpoint,
        'endpoint_scope': value.endpoint_scope, 'protocol': 'openai-completions'}])
    adapter.lookups = []

    def lookup(host, port):
        adapter.observe_thread()
        adapter.lookups.append((host, port))
        return resolver(host, port) if resolver is not None else ['127.0.0.1']

    return ModelTransport(value, policy or approved, socket_io=adapter,
                          resolver=lookup, on_result=on_result)


@contextmanager
def relay(adapter, **kwargs):
    transport = make_transport(adapter, **kwargs)
    try:
        transport.start()
        transport.begin_turn(0)
        yield transport
    finally:
        transport.close()


def request_bytes(transport, *, body=BODY, path='/v1/chat/completions',
                  method='POST', fields=None):
    if fields is None:
        fields = [('Host', f'127.0.0.1:{urlsplit(transport.base_url).port}'),
                  ('Authorization', 'Bearer ' + transport.marker),
                  ('Content-Type', 'application/json'), ('Content-Length', str(len(body)))]
    return (f'{method} {path} HTTP/1.1\r\n' + ''.join(
        f'{name}: {value}\r\n' for name, value in fields) + '\r\n').encode() + body


def read_peer(peer):
    peer.settimeout(2)
    response = http.client.HTTPResponse(peer)
    try:
        response.begin()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        response.close()
        peer.close()
        assert peer.server_connection.closed.wait(2)
        for worker in peer.server_connection.read_threads:
            worker.join(2)
            assert not worker.is_alive()


def exchange(adapter, transport, **kwargs):
    return read_peer(adapter.enqueue(request_bytes(transport, **kwargs)))


@pytest.mark.parametrize('setup_failure', [None, 'getfqdn', 'listen'])
def test_public_start_relays_exact_http_and_parent_credential(owned_io, setup_failure):
    adapter, results = owned_io, []
    transport = make_transport(adapter, on_result=results.append)
    try:
        if setup_failure:
            failure = RuntimeError('controlled setup failure')

            def fail(*args):
                raise failure

            if setup_failure == 'getfqdn':
                adapter.getfqdn = fail
            else:
                create = adapter.socket

                def failing_socket(*args):
                    connection = create(*args)
                    connection.listen = fail
                    return connection

                adapter.socket = failing_socket
            with pytest.raises(RuntimeError) as error:
                transport.start()
            assert error.value is failure
            assert len(adapter.sockets) == 1 and adapter.sockets[0].released
            return
        with pytest.raises(RuntimeError):
            _ = transport.base_url
        transport.start()
        before = len(adapter.sockets)
        transport.start()
        assert len(adapter.sockets) == before
        assert transport.base_url == f'http://127.0.0.1:{adapter.port}/v1'
        assert adapter.events[:4] == [('socket', socket.AF_INET, socket.SOCK_STREAM),
            ('bind', ('127.0.0.1', 0)), ('getfqdn', '127.0.0.1'), ('listen', 5)]
        for invalid in (-1, True, 1.5):
            with pytest.raises(ValueError):
                transport.begin_turn(invalid)
        for invalid in (-1, float('nan'), float('inf')):
            with pytest.raises(ValueError):
                transport.wait_for_results(invalid)
        transport.begin_turn(0)
        assert transport.image_delivery() is None
        adapter.plan(OK.replace(b'\r\nConnection:', b'\r\nSet-Cookie: private\r\nLocation: /hidden\r\nConnection:'))
        fields = [('Host', f'127.0.0.1:{adapter.port}'),
                  ('Authorization', 'Bearer ' + transport.marker),
                  ('Content-Type', 'application/json'), ('Content-Length', str(len(BODY))),
                  ('Cookie', 'child-cookie'), ('Proxy-Authorization', 'child-proxy')]
        status, headers, body = exchange(adapter, transport, fields=fields)
        assert (status, body) == (200, b'{"ok":true}')
        assert 'Set-Cookie' not in headers and 'Location' not in headers
        sent = adapter.connections[0][0].output
        upstream_headers, sent_body = sent.split(b'\r\n\r\n', 1)
        assert sent_body == BODY and upstream_headers.startswith(b'POST /v1/chat/completions HTTP/1.1\r\n')
        assert f'Host: {HOST}:49152'.encode() in upstream_headers
        assert b'Authorization: Bearer ' + KEY.encode() in upstream_headers
        assert not any(value in sent for value in (transport.marker.encode(), b'child-cookie', b'child-proxy'))
        assert results == [None] and transport.wait_for_results(0)
        assert transport.diagnostics() == {'phase': 'complete', 'status': 200, 'code': 'ok',
                                         'admitted': 1, 'finished': 1, 'complete': 1}
        snapshot = transport.diagnostics()
        snapshot['code'] = 'changed'
        assert transport.diagnostics()['code'] == 'ok'
        transport.begin_turn(1)
        assert transport.image_delivery() == {'state': 'unknown', 'error_code': None}
    finally:
        transport.close()


def test_raw_marker_url_headers_and_body_rejections_have_positive_control(owned_io):
    with relay(owned_io) as transport:
        owned_io.plan(OK)
        assert exchange(owned_io, transport)[0] == 200
        fields = [('Host', f'127.0.0.1:{owned_io.port}'),
                  ('Authorization', 'Bearer ' + transport.marker),
                  ('Content-Type', 'application/json'), ('Content-Length', str(len(BODY)))]
        cases = [({'path': path}, 404) for path in (
            '/v1/chat/completions?elsewhere=1', 'http://evil.invalid/v1/chat/completions', '/v1/embeddings')]
        cases += [({'method': method}, 501) for method in ('GET', 'CONNECT')]
        cases += [({'body': body}, code) for body, code in (
            (b'{bad', 400), (b'{"model":"wrong"}', 409),
            (b'{"model":"approved-model","model":"approved-model"}', 400))]
        for index in range(4):
            cases.append(({'fields': fields[:index] + fields[index + 1:]}, 400))
            cases.append(({'fields': fields + [fields[index]]}, 400))
        for name, value, code in (
            ('Authorization', 'Bearer wrong', 401), ('Host', 'evil.invalid', 403),
            ('Content-Type', 'text/plain', 400), ('Content-Length', '-1', 400),
            ('Content-Length', '999999999', 400), ('Content-Length', str(len(BODY) + 1), 400)):
            cases.append(({'fields': [(n, value if n == name else v) for n, v in fields]}, code))
        for header, code in ((('Transfer-Encoding', 'chunked'), 400),
                             (('Content-Encoding', 'gzip'), 400), (('Expect', '100-continue'), 417)):
            cases.append(({'fields': fields + [header]}, code))
        cases.append(({'fields': fields + [('X-Large', 'x' * 65537)]}, 431))
        cases.append(({'fields': fields + [('X-Many', 'value')] * 101}, 431))
        for mutation, expected in cases:
            assert exchange(owned_io, transport, **mutation)[0] == expected, mutation
            assert len(owned_io.connections) == 1
            assert transport.diagnostics()['admitted'] == 1
        raw = owned_io.enqueue(b'POST /v1/chat/completions HTTP/9.0\r\n\r\n')
        # parse_request rejects HTTP/9 before assigning request_version; the
        # baseline handler emits its error body with HTTP/0.9 framing.
        with pytest.raises(http.client.BadStatusLine):
            read_peer(raw)
        assert b'model_request_rejected' in raw.server_connection.output
        assert not raw.server_connection.output.startswith(b'HTTP/')
        assert len(owned_io.connections) == 1


def test_original_size_limits_and_incomplete_response_are_preserved(owned_io):
    results = []
    with relay(owned_io, on_result=results.append) as transport:
        limit = 4 * 1024 * 1024
        prefix = b'{"model":"approved-model","pad":"'
        body = prefix + b'x' * (limit - len(prefix) - 2) + b'"}'
        assert len(body) == limit
        owned_io.plan(OK)
        assert exchange(owned_io, transport, body=body)[0] == 200
        assert exchange(owned_io, transport, body=body + b' ')[0] == 413
        assert len(owned_io.connections) == 1
        response_limit = 16 * 1024 * 1024
        for size, expected in ((response_limit, 200), (response_limit + 1, 502)):
            owned_io.plan((f'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {size}\r\n\r\n').encode() +
                          (b'x' * size if size == response_limit else b''))
            status, _, data = exchange(owned_io, transport)
            assert status == expected
            if status == 200:
                assert len(data) == response_limit
        for headers in (b'Content-Length: 1\r\nContent-Length: 1\r\n',
                        b'Content-Length: 1\r\nTransfer-Encoding: chunked\r\n',
                        b'Content-Encoding: gzip\r\n'):
            owned_io.plan(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n' + headers + b'\r\nx')
            assert exchange(owned_io, transport)[0] == 502
        for response in (
            b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 99\r\n\r\nshort',
            b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nshort\r\n',
            b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n' + b'x' * (response_limit + 1)):
            owned_io.plan(response)
            peer = owned_io.enqueue(request_bytes(transport))
            with pytest.raises(http.client.IncompleteRead):
                read_peer(peer)
            assert not peer.server_connection.output.endswith(b'0\r\n\r\n')
            assert results[-1] is not None and transport.wait_for_results(0)


def test_real_resolver_scope_and_failure_still_precede_upstream_connect(owned_io):
    from aiops.contracts.dsh_model_provider import ModelProviderError
    from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
    approved = ApprovedModelTargets([{'endpoint': f'http://{HOST}:49152/v1',
        'endpoint_scope': 'cluster_internal', 'protocol': 'openai-completions'}])

    class Revocable:
        revoked = False

        def require_allowed(self, endpoint, scope):
            approved.require_allowed(endpoint, scope)
            if self.revoked:
                raise ModelProviderError('revoked', 'revoked')

    policy, answer = Revocable(), ['127.0.0.1']

    def resolver(host, port):
        if answer == ['raise']:
            raise OSError('controlled resolver failure')
        return list(answer)

    with relay(owned_io, resolver=resolver, policy=policy) as transport:
        owned_io.plan(OK)
        assert exchange(owned_io, transport)[0] == 200
        assert owned_io.lookups == [(HOST, 49152)]
        assert owned_io.connections[0][1] == ('127.0.0.1', 49152)
        for values in ([], ['127.0.0.1', '8.8.8.8'], ['0.0.0.0'],
                       ['224.0.0.1'], ['invalid'], ['fe80::1%en0'], ['raise']):
            answer[:] = values
            assert exchange(owned_io, transport)[0] == 502
            assert len(owned_io.connections) == 1
        answer[:] = ['127.0.0.1', '127.0.0.2']
        owned_io.plan(OK)
        assert exchange(owned_io, transport)[0] == 200
        assert len(owned_io.connections) == 2 and owned_io.connections[-1][1] == ('127.0.0.1', 49152)
        lookups = len(owned_io.lookups)
        policy.revoked = True
        assert exchange(owned_io, transport)[0] == 403
        assert len(owned_io.connections) == 2 and len(owned_io.lookups) == lookups


@pytest.mark.parametrize('phase', ['local', 'local_body', 'upstream', 'close', 'resolver'])
def test_deadline_and_close_keep_original_local_and_upstream_outcomes(owned_io, phase):
    from apps.aiops_dsh_runtime.model_transport import ModelTransportError
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    results, resolver_threads = [], []

    def resolver(host, port):
        resolver_threads.append(threading.current_thread())
        entered.set()
        try:
            assert release.wait(2)
            return ['127.0.0.1']
        finally:
            finished.set()

    with relay(owned_io, timeout=.2 if phase in ('local', 'local_body', 'upstream') else 3,
               on_result=results.append, resolver=resolver if phase == 'resolver' else None) as transport:
        try:
            if phase in ('local', 'local_body'):
                wire = (b'POST /v1/chat/completions HTTP/1.1\r\nHost:' if phase == 'local'
                        else request_bytes(transport)[:-1])
                peer = owned_io.enqueue(wire, eof=False)
                assert peer.server_connection.waiting.wait(1)
                assert peer.server_connection.closed.wait(1)
                assert transport.diagnostics()['admitted'] == 0 and results == []
                assert not owned_io.connections
                peer.close()
            elif phase == 'resolver':
                peer = owned_io.enqueue(request_bytes(transport))
                assert entered.wait(1)
                with pytest.raises(ModelTransportError, match='model_transport_close_incomplete'):
                    transport.close()
                assert not finished.is_set() and any(worker.is_alive() for worker in resolver_threads)
                assert results == ['provider_unavailable'] and not owned_io.connections
                with pytest.raises(http.client.RemoteDisconnected):
                    read_peer(peer)
                assert transport.wait_for_results(0)
            else:
                response = owned_io.plan(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n'
                    b'Connection: close\r\n\r\ndata: partial\n\n', eof=False)
                peer = owned_io.enqueue(request_bytes(transport))
                assert response.connected.wait(1) and response.socket.waiting.wait(1)
                if phase == 'close':
                    assert transport.close() is None
                with pytest.raises(http.client.IncompleteRead):
                    read_peer(peer)
                assert results == ['timeout' if phase == 'upstream' else 'provider_unavailable']
                assert transport.wait_for_results(0) and transport.diagnostics()['complete'] == 0
            if phase == 'resolver':
                release.set()
                for worker in resolver_threads:
                    worker.join(2)
            assert transport.close() is None and transport.close() is None
            with pytest.raises(ModelTransportError) as error:
                transport.start()
            assert error.value.code == 'model_transport_closed' and error.value.status == 503
        finally:
            release.set()
            for worker in resolver_threads:
                worker.join(2)
                assert not worker.is_alive()


def test_four_request_limit_rejects_fifth_then_recovers(owned_io):
    with relay(owned_io) as transport:
        peers = [owned_io.enqueue(b'POST /v1/chat/completions HTTP/1.1\r\n', eof=False)
                 for _ in range(4)]
        for peer in peers:
            assert peer.server_connection.waiting.wait(1)
        fifth = owned_io.enqueue(b'', eof=False)
        assert fifth.accepted.wait(1) and fifth.server_connection.closed.wait(1)
        assert not fifth.server_connection.read_entered.is_set()
        assert not owned_io.connections and transport.diagnostics()['admitted'] == 0
        fifth.close()
        for peer in peers:
            peer.shutdown(socket.SHUT_WR)
            assert read_peer(peer)[0] == 400
        owned_io.plan(OK)
        assert exchange(owned_io, transport)[0] == 200
        assert len(owned_io.connections) == 1


def test_done_waits_for_http_eof_and_result_precedes_terminal_bytes(owned_io):
    results, terminals = [], []
    done = b'data: [DONE]\n\n'
    with relay(owned_io, on_result=results.append) as transport:
        plan = owned_io.plan(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n'
                             b'Connection: close\r\n\r\n' + done, eof=False)
        peer = owned_io.enqueue(request_bytes(transport))
        peer.settimeout(2)
        response = http.client.HTTPResponse(peer)
        try:
            response.begin()
            assert response.read(len(done)) == done
            assert not transport.wait_for_results(.01) and results == []

            def observe_write(connection, data):
                if connection is peer.server_connection and data == b'0\r\n\r\n':
                    terminals.append(list(results))

            owned_io.on_write = observe_write
            plan.finish()
            assert response.read() == b''
            assert transport.wait_for_results(1) and results == [None] and terminals == [[None]]
            assert transport.diagnostics()['complete'] == 1
        finally:
            response.close()
            peer.close()


def test_real_parent_assembly_consumes_transport_base_url_and_marker(owned_io, tmp_path):
    from aiops.contracts.dsh_model_provider import ProviderRevision
    from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
    from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
    from apps.aiops_dsh_runtime.model_transport import ModelTransport
    from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshSdkAdapter
    configs, harnesses, transports = [], [], []

    class Harness:
        def __init__(self, kwargs):
            self.kwargs, self.client = kwargs, object()
            self.starts = self.closes = 0

        def start(self):
            self.starts += 1

        def close(self):
            self.closes += 1

    def sdk(config):
        configs.append(config)

        def harness(**kwargs):
            result = Harness(kwargs)
            harnesses.append(result)
            return result

        return DshSdkAdapter(config, harness_factory=harness, version_provider=lambda name: '0.2.1rc2')

    def transport(value, targets, **kwargs):
        result = ModelTransport(value, targets, socket_io=owned_io,
                                resolver=lambda host, port: ['127.0.0.1'], **kwargs)
        transports.append(result)
        return result

    value = ProviderRevision('consumer-owned', f'http://{HOST}:49152/v1',
                             'cluster_internal', 'approved-model', 3, KEY)
    targets = ApprovedModelTargets([{'endpoint': value.endpoint, 'endpoint_scope': value.endpoint_scope,
                                    'protocol': 'openai-completions'}])
    config = DshRuntimeConfig(dsh_home=tmp_path / 'home', workspace=tmp_path / 'work',
                             runtime_dir=tmp_path / 'runtime', dsh_bin=tmp_path / 'never-executed')
    runtime = NativeModelRuntime(config, targets, transport_factory=transport, sdk_factory=sdk)
    try:
        runtime.activate(value)
        current = transports[0]
        assert configs[0].base_url == current.base_url and configs[0].api_key == current.marker
        assert current.marker != KEY and KEY not in repr(harnesses[0].kwargs)
        assert harnesses[0].starts == 1 and runtime.active_model_revision == value.revision
        owned_io.plan(OK)
        assert exchange(owned_io, current)[0] == 200 and current.wait_for_results(0)
        assert runtime.provider_result('not-dispatched', value.revision) is None
    finally:
        runtime.close()
    assert harnesses[0].closes == 1 and owned_io.listener.closed.is_set()
