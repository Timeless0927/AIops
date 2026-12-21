"""DSH mount transport for stdlib HTTP adapters; authorization stays with callers.

The Gateway and runtime use the same byte carrier with different fixed upstream
mounts. No RPC decoding, session state, browser authentication or routing policy
lives here. This module is unmounted unless assembly explicitly supplies it.
"""
from __future__ import annotations

import http.client
import socket
import threading
from urllib.parse import urlsplit


_HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
        'te', 'trailer', 'transfer-encoding', 'upgrade'}


class DshWebTransport:
    def __init__(self, upstream_url, *, upstream_prefix='/', tls_context=None,
                 request_headers=None, observe=None, timeout=15):
        parsed = urlsplit(upstream_url)
        if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
                or parsed.username or parsed.password or parsed.path not in {'', '/'}
                or parsed.query or parsed.fragment or upstream_prefix not in {'/', '/dsh/'}):
            raise ValueError('DSH transport requires a fixed root upstream and mount')
        if parsed.scheme == 'https' and tls_context is None:
            raise ValueError('DSH TLS upstream requires an explicit verifying context')
        self.upstream = parsed
        self.upstream_prefix = upstream_prefix
        self.tls_context = tls_context
        self.request_headers = request_headers or (lambda *_: {})
        self.observe = observe or (lambda _event: None)
        self.timeout = timeout

    def forward(self, handler, body, *, trusted_headers=None, is_current=None, content_current=None):
        """Forward one authenticated /dsh/ request, including an upgraded socket.

        ``request_headers(method, upstream_path, body)`` supplies trusted service
        authentication or Host admission headers. Incoming credentials are never
        implicitly passed across either trust boundary.
        ``content_current`` gates each upstream block after reading it and before
        writing browser content, including already-buffered upgraded bytes.
        """
        if not handler.path.startswith('/dsh/') or '\r' in handler.path or '\n' in handler.path:
            raise ValueError('Not a DSH mount path')
        path = self.upstream_prefix + handler.path[len('/dsh/'):]
        websocket = handler.headers.get('Upgrade', '').lower() == 'websocket'
        if websocket and (handler.command != 'GET' or body
                          or 'upgrade' not in {x.strip().lower() for x in
                              handler.headers.get('Connection', '').split(',')}):
            raise ValueError('Invalid WebSocket upgrade')
        excluded = _HOP | {x.strip().lower() for x in handler.headers.get('Connection', '').split(',')}
        headers = {k: v for k, v in handler.headers.items()
                   if k.lower() not in excluded | {'host', 'cookie', 'authorization', 'content-length'}
                   and not k.lower().startswith('x-aiops-')}
        headers.update({'Host': self.upstream.netloc, 'Content-Length': str(len(body))})
        if websocket:
            headers.update({'Connection': 'Upgrade', 'Upgrade': 'websocket'})
        else:
            headers['Connection'] = 'close'
        headers.update(trusted_headers or {})
        headers.update(self.request_headers(handler.command, path, body))
        conn_type = http.client.HTTPSConnection if self.upstream.scheme == 'https' else http.client.HTTPConnection
        options = {'context': self.tls_context} if self.upstream.scheme == 'https' else {}
        connection = conn_type(self.upstream.hostname, self.upstream.port, timeout=self.timeout, **options)
        response = None
        try:
            if is_current is not None and not is_current():
                raise ConnectionAbortedError('DSH route is no longer current')
            connection.request(handler.command, path, body=body or None, headers=headers)
            upstream_socket = connection.sock
            response = connection.getresponse()
            if is_current is not None and not is_current():
                raise ConnectionAbortedError('DSH route is no longer current')
            event = {'path': urlsplit(handler.path).path, 'status': response.status}
            response_headers = response.getheaders()
            handler.send_response_only(response.status, response.reason)
            forbidden = _HOP | {'set-cookie', 'server', 'date'}
            for name, value in response_headers:
                if name.lower() not in forbidden:
                    if name.lower() == 'location' and value.startswith(self.upstream_prefix):
                        value = '/dsh/' + value[len(self.upstream_prefix):]
                    handler.send_header(name, value)
            if websocket and response.status == 101:
                handler.send_header('Connection', 'Upgrade')
                handler.send_header('Upgrade', 'websocket')
            else:
                handler.send_header('Connection', 'close')
            handler.end_headers()
            handler.wfile.flush()
            handler.close_connection = True
            if websocket and response.status == 101:
                self.observe({'kind': 'ws-open', **event})
                counts = self._relay(handler, response.fp, upstream_socket, is_current, content_current)
                self.observe({'kind': 'ws-close', **event, **counts})
            else:
                count = 0
                while data := response.read1(65536):
                    if is_current is not None and not is_current():
                        break
                    if content_current is not None and not content_current():
                        break
                    handler.wfile.write(data)
                    handler.wfile.flush()
                    count += len(data)
                self.observe({'kind': 'http', **event, 'response_bytes': count})
        finally:
            if response is not None:
                response.close()
            connection.close()

    @staticmethod
    def _relay(handler, upstream_reader, upstream_socket, is_current=None, content_current=None):
        # Read the existing file objects, not recv() on their sockets: both HTTP
        # parsers may already have buffered the first upgraded protocol bytes.
        handler.connection.settimeout(None)
        upstream_socket.settimeout(None)
        counts = {'client_bytes': 0, 'upstream_bytes': 0}
        done = threading.Event()

        def stop():
            done.set()
            for sock in (handler.connection, upstream_socket):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        def pump(reader, send, key, content_check=None):
            try:
                read = getattr(reader, 'read1', reader.read)
                while data := read(65536):
                    if content_check is not None and not content_check():
                        break
                    send(data)
                    counts[key] += len(data)
            except OSError:
                pass  # Disconnect ends this tunnel, never retries a request.
            finally:
                stop()

        def check_session():
            try:
                while not done.wait(1):
                    if not is_current():
                        break
            finally:
                stop()

        guard = threading.Thread(target=check_session, name='dsh-web-session') if is_current else None
        if guard:
            guard.start()
        worker = threading.Thread(target=pump,
            args=(handler.rfile, upstream_socket.sendall, 'client_bytes'), name='dsh-web-upstream')
        worker.start()
        try:
            pump(upstream_reader, handler.connection.sendall, 'upstream_bytes', content_current)
        finally:
            stop()
            worker.join(5)
            if guard:
                guard.join(5)
                if guard.is_alive():
                    raise TimeoutError('DSH session guard did not stop')
        if worker.is_alive():
            raise TimeoutError('DSH tunnel worker did not stop')
        return counts
