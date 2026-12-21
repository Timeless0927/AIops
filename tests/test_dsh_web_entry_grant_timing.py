"""Public Entry/Access/carrier requests keep a valid delayed grant refreshed."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Barrier, Event, Thread
import zlib

import pytest
from apps.aiops_k8s_gateway.dsh_web_entry import DshWebEntry
from apps.dsh_web_transport import DshWebTransport
from test_dsh_web_entry import browser_request, configured
from test_gateway_session_status import identity


@contextmanager
def listening(handler):
    class Server(ThreadingHTTPServer):
        daemon_threads = False
    with Server(('0.0.0.0', 0), handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(4)
            assert not thread.is_alive()


@pytest.mark.parametrize('second_time,change', [(114, None), (115, None), (117, 'scope'), (117, 'logout')])
def test_delayed_route_refreshes_original_grant_before_expiry(identity, second_time, change):
    case = configured(identity)
    clock = identity.now
    assert clock == [100]
    ready = Barrier(2, action=lambda: clock.__setitem__(0, 112), timeout=5)
    second = Event()
    encoder = zlib.compressobj(wbits=31)
    prefix = encoder.compress(b'const value = "') + encoder.flush(zlib.Z_SYNC_FLUSH)
    suffix = encoder.compress(b'complete";') + encoder.flush()

    class Host(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def do_GET(self):
            self.send_response_only(200)
            self.send_header('Transfer-Encoding', 'chunked')
            self.send_header('Content-Encoding', 'gzip')
            self.end_headers()
            for chunk in (prefix, suffix):
                if chunk is suffix:
                    assert second.wait(8)
                self.wfile.write(b'%x\r\n' % len(chunk) + chunk + b'\r\n')
            self.wfile.write(b'0\r\n\r\n')

    traces = {'early': [], 'late': []}
    with listening(Host) as port:
        transport = DshWebTransport(f'http://127.0.0.1:{port}')

        class Runtime:
            def __init__(self, mode):
                self.mode = mode

            def resolve(self, native_id):
                assert native_id is None
                if self.mode == 'late':
                    ready.wait()
                return {'owner_kind': 'history'}

            def forward(self, handler, body, *, is_current, **kwargs):
                if self.mode == 'early':
                    ready.wait()

                def check():
                    answer = is_current()
                    traces[self.mode].append((clock[0], answer))
                    return answer

                transport.forward(handler, body, is_current=check)

        entries = {mode: DshWebEntry(identity=identity.adapter, sessions=identity.sessions,
            access=case.access, commands=case.entry.commands, runtime=Runtime(mode), enabled=True)
            for mode in traces}

        class Gateway(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                assert entries[self.path.split('/')[-1]].dispatch(self, self.path)

        with listening(Gateway) as gateway_port:
            def finish():
                clock[0] = second_time
                if change == 'scope':
                    case.chats.clear()
                elif change == 'logout':
                    identity.sessions.revoke(case.session.token)
                second.set()
            both_read = Barrier(2, action=finish, timeout=5)

            def fetch(mode):
                conn = HTTPConnection('127.0.0.1', gateway_port, timeout=8)
                try:
                    conn.request('GET', '/dsh/assets/' + mode, headers={'Cookie': 'aiops_session=' + case.session.token})
                    with conn.getresponse() as response:
                        assert (response.status, response.getheader('Content-Encoding'), response.getheader('Connection')) == (200, 'gzip', 'close')
                        assert not response.chunked and response.length is None
                        assert response.read(len(prefix)) == prefix
                        both_read.wait()
                        return prefix + response.read()
                finally:
                    conn.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                early, late = pool.map(fetch, traces)

    expected = prefix if change else prefix + suffix
    assert early == late == expected
    assert traces['late'][-1] == (second_time, not change)
    assert traces['early'][-1] == (second_time, not change)
    assert case.published[0]['validUntil'] == 115
    assert all(grant['validUntil'] in {115, 127, 132} for grant in case.published)
    if not change:
        assert {grant['rev'] for grant in case.published} == {1}
        assert all(grant['sessions'] == case.published[0]['sessions'] for grant in case.published)
    decoded = zlib.decompressobj(wbits=31)
    assert decoded.decompress(late) == (b'const value = "' if change else b'const value = "complete";')
    assert decoded.eof == (not change)
    print(f't={second_time} early={len(early)} late={len(late)} late_gzip_eof={decoded.eof} traces={traces}')


@pytest.mark.parametrize('change', ['scope', 'logout', 'expired'])
def test_delayed_route_still_stops_for_revocation_or_expired_grant(identity, change):
    case = configured(identity)
    resolve = case.entry.runtime.resolve

    def delayed(native_id):
        identity.now[0] = 115 if change == 'expired' else 112
        return resolve(native_id)

    case.entry.runtime.resolve = delayed
    request = browser_request(case, '/dsh/assets/test.js')
    assert case.entry.dispatch(request, request.path)
    if change == 'scope':
        case.chats.clear()
    elif change == 'logout':
        identity.sessions.revoke(case.session.token)
    current = case.forwarded[-1][2]['is_current']
    assert current() is False
    assert len(case.published) == (2 if change == 'scope' else 1)
