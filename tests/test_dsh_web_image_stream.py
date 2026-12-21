"""Real persisted image gates and production carriers, with memory-only peers."""
from contextlib import closing
import io
import json
import sqlite3
from threading import Event
from types import SimpleNamespace

import pytest

from apps.aiops_k8s_gateway.dsh_web_access import DshWebAccess
from apps.aiops_k8s_gateway.dsh_web_entry import DshWebEntry
from apps.aiops_k8s_gateway.dsh_web_commands import DshWebCommands
from dsh_gateway_fixtures import gateway_state
from test_dsh_web_commands_http import boundary
from test_dsh_web_entry import Request, read_envelope
from test_dsh_web_runtime_client import client
from test_gateway_dsh_messages import NativeTransport, core, message


@pytest.fixture
def case(tmp_path, monkeypatch):
    state = gateway_state(tmp_path)
    native = NativeTransport()
    native.epoch = 'epoch'
    service, chats, _, _ = core(state, native)
    session = state.session('admin')
    ids = []
    for key in ('first', 'second'):
        chat = chats.create(session.actor.actor_id, idempotency_key=key)
        service.submit_input(session, chat['id'], message(), request_id='seed')
        ids.append((chat['id'], native.inputs[-1][0]))
    bridge, signed = client()
    commands = DshWebCommands(chat=service, database=state.database, runtime=native, clock=lambda: state.now[0])
    adapter = boundary(state, commands)
    access = DshWebAccess(identity=adapter.identity, sessions=state.sessions, database=state.database,
        clock=lambda: state.now[0], nonce=lambda: 'n' * 24, key=b'k' * 32, origin='https://platform.test',
        readable_native=lambda session, chat_id, **kwargs: service.readable_native(
            session, chat_id, request_id='read', **kwargs),
        chats_for=lambda session: chats.list(session.actor.actor_id),
        runtime_epoch=lambda: 'epoch', publish_grant=bridge.publish_grant)
    entry = DshWebEntry(identity=adapter.identity, sessions=state.sessions,
        access=access, commands=adapter, runtime=bridge, enabled=True)
    current = []
    forward = bridge.forward

    def observe_forward(*args, **kwargs):
        current.append(kwargs['is_current'])
        return forward(*args, **kwargs)
    monkeypatch.setattr(bridge, 'forward', observe_forward)

    def forbidden(*args, **kwargs):
        pytest.fail('Content reads must not call Runtime/proof or dispatch')
    for name in ('health', 'view', 'submit', 'history', 'trace'):
        monkeypatch.setattr(native, name, forbidden)

    def receipt(delivery, seq=None, *, index=0):
        with state.database.connect() as conn:
            conn.execute('UPDATE dsh_chat_inputs SET image_delivery_state=?,image_delivery_seq=? WHERE chat_id=?',
                         (delivery, seq, ids[index][0]))

    def snapshot():
        with closing(sqlite3.connect(state.database.db_path)) as conn:
            return {table: conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid').fetchall()
                    for table in ('dsh_chat_inputs', 'dsh_chat_links', 'chat_attachments',
                                  'connector_commands', 'admin_audit')}

    return SimpleNamespace(state=state, session=session, ids=ids, access=access, entry=entry,
        bridge=bridge, signed=signed, receipt=receipt, snapshot=snapshot, started=state.now[0],
        native=native, current=current)


class MemorySocket:
    def __init__(self):
        self.stopped, self.body = Event(), bytearray()

    def settimeout(self, value):
        pass

    def sendall(self, data):
        self.body.extend(data)

    def shutdown(self, how):
        self.stopped.set()


class ClientReader:
    def __init__(self, socket):
        self.socket = socket

    def read(self, size):
        assert self.socket.stopped.wait(3), 'Tunnel did not stop its client reader'
        return b''


def carry(case, monkeypatch, carrier, on_read, *, scoped=True, blocks=(b'ordinary-answer',), static=False):
    """Run actual Entry→signed Runtime forward→carrier; no socket/listener."""
    browser, upstream = MemorySocket(), MemorySocket()
    path = ('/dsh/session/' + case.ids[0][1] if scoped else '/dsh')
    path += '/api/session/page' if carrier == 'http' else '/api/remote.mux'
    if static:
        path = '/dsh/plugins/client.js'
    body = json.dumps(read_envelope(case.ids[0][1])).encode() if carrier == 'http' and not static else b''
    request = Request(path, method='POST' if body else 'GET', body=body, headers={
        'Cookie': 'aiops_session=' + case.session.token, 'Origin': 'https://platform.test',
        'Content-Type': 'application/json', 'Content-Length': str(len(body)),
        **({'Connection': 'Upgrade', 'Upgrade': 'websocket'} if carrier != 'http' else {})})
    request.connection = browser
    if carrier != 'http':
        request.rfile = ClientReader(browser)
    request.send_response_only = lambda status, reason: request.send_response(status)

    class Reader:
        def __init__(self):
            self.blocks, self.index = list(blocks), 0

        def read1(self, size):
            if not self.blocks:
                return b''
            if carrier != 'ws-buffered':
                on_read(self.index)
            self.index += 1
            return self.blocks.pop(0)

        read = read1

    reader = Reader()  # ws-buffered content is already in the HTTP parser's fp.

    class Response:
        status, reason = (200, 'OK') if carrier == 'http' else (101, 'Switching Protocols')
        fp = reader
        closed = False

        def getheaders(self):
            return []

        read1 = staticmethod(reader.read1)

        def close(self):
            self.closed = True

    response = Response()

    class Connection:
        sock = upstream
        closed = False

        def __init__(self, host, port, **kwargs):
            assert host == 'runtime.test'

        def request(self, method, path, body, headers):
            assert path.startswith('/internal/v1/dsh-web/routes/')

        def getresponse(self):
            if carrier == 'ws-buffered':
                on_read(0)  # Commit while the upgrade parser already has content.
            return response

        def close(self):
            self.closed = True

    monkeypatch.setattr('http.client.HTTPSConnection', Connection)
    assert case.entry.dispatch(request, request.path)
    assert request.status == response.status
    assert response.closed and request.close_connection
    if carrier != 'http':
        assert browser.stopped.is_set() and upstream.stopped.is_set()
    return request.wfile.getvalue() if carrier == 'http' else bytes(browser.body)


@pytest.mark.parametrize('carrier', ['http', 'ws', 'ws-buffered'])
@pytest.mark.parametrize('change', ['pending', 'unknown', 'withheld-changed', 'withheld-removed', 'read-error'])
def test_image_gate_precedes_browser_write_on_open_read(case, monkeypatch, carrier, change, tmp_path):
    if change.startswith('withheld-'):
        case.receipt('failed', 42)
    after = []

    def ready(index):
        grant = next(value for path, value in case.signed.calls if path.endswith('/grants'))
        case.state.now[0] = case.started + 1  # Still before the 5-second refresh.
        assert case.state.now[0] < grant['validUntil']
        if change in {'pending', 'unknown'}:
            case.receipt(change)
        elif change == 'withheld-changed':
            case.receipt('failed', 43)  # Same cardinality, different exact seq.
        elif change == 'withheld-removed':
            case.receipt('complete', 42)
        else:
            case.access.database = SimpleNamespace(db_path=tmp_path / 'missing.db')
        assert case.current[0]()  # The actual forwarded ordinary guard still permits this block.
        assert len([p for p, _ in case.signed.calls if p.endswith('/grants')]) == 1
        case.access.readable_native = lambda *a, **k: pytest.fail('No full refresh per block')
        after.append(case.snapshot())

    assert carry(case, monkeypatch, carrier, ready) == b''
    assert case.snapshot() == after[0]
    assert not (tmp_path / 'missing.db').exists()
    assert len(case.native.inputs) == 2


@pytest.mark.parametrize('carrier', ['http', 'ws', 'ws-buffered'])
@pytest.mark.parametrize('delivery', ['complete-new-grant', 'no-image', 'unchanged-withheld'])
def test_current_content_snapshot_delivers_readable_bytes(case, monkeypatch, carrier, delivery):
    if delivery == 'complete-new-grant':
        case.receipt('unknown')
        # Controlled persisted completion precedes this new authorization.
        case.receipt('complete', 42)
    elif delivery == 'unchanged-withheld':
        case.receipt('failed', 42)
    before = case.snapshot()

    def ready(index):
        case.state.now[0] = case.started + 1
        case.access.readable_native = lambda *a, **k: pytest.fail('No full refresh per block')

    assert carry(case, monkeypatch, carrier, ready) == b'ordinary-answer'
    assert case.snapshot() == before
    assert len(case.native.inputs) == 2


@pytest.mark.parametrize('carrier', ['http', 'ws'])
def test_each_block_rechecks_persisted_state_after_reading(case, monkeypatch, carrier):
    def ready(index):
        case.state.now[0] = case.started + 1
        if index == 1:
            case.receipt('pending')
    assert carry(case, monkeypatch, carrier, ready, blocks=(b'old-readable', b'new-withheld')) == b'old-readable'


@pytest.mark.parametrize('scoped', [True, False])
def test_scoped_sid_and_opaque_mux_use_only_their_authorized_upper_bound(case, monkeypatch, scoped):
    def ready(index):
        case.state.now[0] = case.started + 1
        case.receipt('unknown', index=1)
    received = carry(case, monkeypatch, 'ws', ready, scoped=scoped)
    assert received == (b'ordinary-answer' if scoped else b'')


def test_content_guard_freezes_withheld_and_refuses_absent_authorized_sid(case):
    case.receipt('failed', 42)
    grant = case.access.refresh(case.session)
    current = case.access.content_guard(grant, native_id=case.ids[0][1])
    assert current()
    for item in grant['sessions']:
        item['withheld'].clear()
    case.receipt('complete', 42)
    assert not current()  # Cannot silently adopt the grant's changed list.
    assert not case.access.content_guard(grant, native_id='absent')()
    missing = {'sessions': [{'nativeId': 'missing-link', 'withheld': []}]}
    assert not case.access.content_guard(missing)()


def test_static_assets_do_not_depend_on_persisted_image_content_gate(case, monkeypatch):
    def ready(index):
        case.receipt('unknown')
        case.access.database = SimpleNamespace(db_path=case.state.database.db_path.parent / 'missing.db')
    monkeypatch.setattr(case.access, 'content_guard', lambda *a, **k: pytest.fail('Static content must stay independent'))
    assert carry(case, monkeypatch, 'http', ready, static=True) == b'ordinary-answer'


def test_runtime_route_consumer_forwards_without_a_gateway_image_gate(monkeypatch):
    from apps.aiops_dsh_runtime.web_routing import HostWebEndpoint, HostWebRoute, RuntimeWebRouter

    route = HostWebRoute('epoch', 'native', 'g1', 'history', HostWebEndpoint('http://127.0.0.1:31000', 42, 'lease'))
    router = RuntimeWebRouter(SimpleNamespace(web_route=lambda **kwargs: route), runtime_epoch=lambda: 'epoch')
    request = Request(router.mount(route.descriptor()) + 'assets/app.js')
    request.send_response_only = lambda status, reason: request.send_response(status)
    body = io.BytesIO(b'unchanged-runtime-content')

    class Response:
        status, reason = 200, 'OK'
        def getheaders(self): return []
        read1 = staticmethod(body.read1)
        def close(self): body.close()

    class Connection:
        sock = None
        def __init__(self, host, port, **kwargs):
            assert (host, port) == ('127.0.0.1', 31000)
        def request(self, method, path, body, headers):
            assert method == 'GET' and path == '/assets/app.js'
            assert headers['Origin'] == 'http://127.0.0.1:31000'
        def getresponse(self): return Response()
        def close(self): pass

    monkeypatch.setattr('http.client.HTTPConnection', Connection)
    router.handle(request, b'', trusted_headers={}, runtime_epoch='epoch')
    assert request.wfile.getvalue() == b'unchanged-runtime-content'
    assert request.close_connection and body.closed
