"""Bounded HTTPS I/O shared by observability data and control transports.

Runtime assembly supplies approved addresses, CA/cert contexts and peer pins.
This module never discovers credentials or authorizes a User/ServiceAccount:
callers still supply projected-token headers and run the existing TokenReview.
No DNS, proxy, redirect, retry or connection pool is implicit here.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import http.client
from http.server import ThreadingHTTPServer
import ipaddress
import math
import re
import socket
import ssl
import threading
from urllib.parse import urlsplit


MAX_BODY = 524288
MAX_HEADERS = 16384


class NetworkError(ValueError):
    """Token-free transport failure; not a domain authorization decision."""


def _check(condition, reason):
    if not condition:
        raise NetworkError(reason)


def _limit(value, maximum):
    _check(type(value) is int and 1 <= value <= maximum, 'invalid_limit')
    return value


class _Budget:
    def __init__(self, deadline, clock):
        self.clock, self.deadline = clock, deadline
        self.last = None
        _check(type(deadline) in (int, float) and math.isfinite(deadline), 'invalid_deadline')
        _check(self.remaining() <= 12, 'invalid_deadline')

    def remaining(self):
        now = self.clock()
        _check(type(now) in (int, float) and math.isfinite(now)
               and (self.last is None or now >= self.last), 'invalid_clock')
        self.last = now
        if now >= self.deadline:
            raise TimeoutError('observability_deadline_exceeded')
        return self.deadline - now

    def arm(self, connection):
        connection.settimeout(self.remaining())


@dataclass(frozen=True)
class TLSPeer:
    identity: str
    certificate_sha256: str

    def __post_init__(self):
        _check(type(self.identity) is str and 0 < len(self.identity) <= 1024
               and not any(ord(c) < 32 or ord(c) == 127 for c in self.identity), 'invalid_peer')
        _check(type(self.certificate_sha256) is str
               and re.fullmatch('[0-9a-f]{64}', self.certificate_sha256), 'invalid_peer')


def peer_identity(connection, peers):
    """Map a verified TLS certificate to one explicit approved peer identity."""
    _check(type(peers) is tuple and 1 <= len(peers) <= 64
           and all(type(p) is TLSPeer for p in peers), 'peer_unavailable')
    certificate = connection.getpeercert(binary_form=True)
    _check(type(certificate) is bytes and bool(certificate), 'peer_certificate_missing')
    digest = hashlib.sha256(certificate).hexdigest()
    matches = [p.identity for p in peers if p.certificate_sha256 == digest]
    _check(len(matches) == 1, 'peer_mismatch')
    return matches[0]


def _context(context, *, server=False):
    _check(isinstance(context, ssl.SSLContext) and context.verify_mode == ssl.CERT_REQUIRED
           and context.protocol == (ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
           and context.minimum_version >= ssl.TLSVersion.TLSv1_2
           and (server or context.check_hostname), 'verified_tls_required')


def _abort(connection):
    if connection is None:
        return
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    finally:
        connection.close()


class _Reader:
    """One raw read per budget check, including slow-drip HTTP headers."""
    def __init__(self, raw, connection, budget, maximum, header_limit=MAX_HEADERS):
        self.raw, self.connection, self.budget = raw, connection, budget
        self.remaining_bytes = maximum
        self.header_left = header_limit

    def read1(self, size):
        _check(type(size) is int and size >= 0, 'unbounded_read_forbidden')
        if size == 0:
            return b''
        _check(self.remaining_bytes > 0, 'input_too_large')
        self.budget.arm(self.connection)
        read = getattr(self.raw, 'read1', self.raw.read)
        value = read(min(size, self.remaining_bytes, 8192))
        self.budget.remaining()
        self.remaining_bytes -= len(value)
        return value

    def read(self, size):
        _check(type(size) is int and size >= 0, 'unbounded_read_forbidden')
        result = bytearray()
        while len(result) < size:
            part = self.read1(size - len(result))
            if not part:
                break
            result.extend(part)
        return bytes(result)

    def readline(self, size=-1):
        result = bytearray()
        while size < 0 or len(result) < size:
            _check(self.header_left > 0, 'headers_too_large')
            part = self.read1(1)
            if not part:
                break
            self.header_left -= len(part)
            result.extend(part)
            if part == b'\n':
                break
        return bytes(result)

    def close(self):
        self.raw.close()

    def flush(self):
        # HTTPResponse.close flushes its read-only file even on expired input.
        self.raw.flush()


class _ResponseSocket:
    def __init__(self, connection, budget, maximum):
        self.connection, self.budget, self.maximum = connection, budget, maximum

    def makefile(self, mode):
        return _Reader(self.connection.makefile(mode, buffering=0), self.connection,
                       self.budget, self.maximum)


class _StrictChunkedResponse(http.client.HTTPResponse):
    """HTTPResponse decoding with exact CRLF and no extensions or trailers.

    Only the data-source opt-in uses this parser. The existing Reader charges
    every framing byte against the same wire, metadata and absolute I/O budget.
    """
    def __init__(self, sock, *, maximum, **kwargs):
        super().__init__(sock, **kwargs)
        self.maximum = maximum

    def _get_chunk_left(self):
        if self.chunk_left:
            return self.chunk_left
        if self.chunk_left is not None:
            delimiter = self.fp.read(2)
            _check(len(delimiter) == 2, 'incomplete_response')
            _check(delimiter == b'\r\n', 'invalid_framing')
        line = self.fp.readline(9)
        _check(bool(line), 'incomplete_response')
        _check(re.fullmatch(rb'[0-9a-fA-F]{1,6}\r\n', line), 'invalid_framing')
        digits = line[:-2].lstrip(b'0').lower() or b'0'
        ceiling = f'{self.maximum:x}'.encode('ascii')
        _check(len(digits) < len(ceiling) or
               (len(digits) == len(ceiling) and digits <= ceiling), 'input_too_large')
        size = int(digits, 16)  # length and numeric ceiling were checked before int
        if size == 0:
            trailer = self.fp.readline(3)
            _check(len(trailer) == 2, 'incomplete_response' if len(trailer) < 2 else 'invalid_framing')
            _check(trailer == b'\r\n', 'invalid_framing')
            self._close_conn()
            self.chunk_left = None
        else:
            self.chunk_left = size
        return self.chunk_left

    def _read1_chunked(self, size):
        try:
            return super()._read1_chunked(size)
        except http.client.IncompleteRead:
            raise NetworkError('incomplete_response') from None


class _HTTPSConnection(http.client.HTTPConnection):
    """Direct numeric dialing keeps DNS outside this request's I/O budget."""
    def __init__(self, *, host, port, address, context, budget):
        super().__init__(host, port, timeout=budget.remaining())
        self.address, self.context, self.budget = address, context, budget
        self._transport, self._stopped, self._lock = None, False, threading.Lock()

    def _own(self, transport):
        with self._lock:
            if self._stopped:
                _abort(transport)
                raise NetworkError('client_closed')
            self._transport = transport

    def connect(self):
        with self._lock:
            _check(not self._stopped, 'client_closed')
        family = socket.AF_INET6 if ipaddress.ip_address(self.address[0]).version == 6 else socket.AF_INET
        raw = socket.socket(family, socket.SOCK_STREAM)
        self._own(raw)
        try:
            self.budget.arm(raw)
            raw.connect(self.address)
            self.budget.arm(raw)
            wrapped = self.context.wrap_socket(raw, server_hostname=self.host, do_handshake_on_connect=False)
            self._own(wrapped)
            self.budget.arm(wrapped)
            wrapped.do_handshake()
            self.budget.remaining()
            self.sock = wrapped
        except BaseException:
            self.abort()
            raise

    def abort(self):
        with self._lock:
            self._stopped = True
            transport, self._transport = self._transport, None
        _abort(transport)
        self.close()

    def send(self, data):
        _check(not self._stopped, 'client_closed')
        self.budget.arm(self.sock)
        super().send(data)
        self.budget.remaining()
        _check(not self._stopped, 'client_closed')


@dataclass(frozen=True)
class HTTPSResponse:
    raw: bytes
    status: int
    headers: tuple[tuple[str, str], ...]
    method: str
    url: str
    request_headers: tuple[tuple[str, str], ...]
    body: bytes
    peer: str
    # Keep implicit HTTP framing visible separately from caller-owned headers.
    wire_headers: tuple[tuple[str, str], ...]


class HTTPSClient:
    """One approved HTTPS origin, bounded concurrent one-shot requests."""
    def __init__(self, *, origin, address, tls_context, peer, clock, capacity=4,
                 connection_factory=None):
        parsed = urlsplit(origin)
        _check(parsed.scheme == 'https' and parsed.hostname and not parsed.username
               and not parsed.password and not parsed.path and not parsed.query and not parsed.fragment
               and origin == 'https://' + parsed.netloc, 'invalid_origin')
        _check(type(address) is tuple and len(address) == 2 and type(address[0]) is str
               and type(address[1]) is int and address[1] == (parsed.port or 443), 'invalid_address')
        ipaddress.ip_address(address[0])
        _context(tls_context)
        _check(type(peer) is TLSPeer and callable(clock), 'invalid_assembly')
        self.origin, self.address, self.context, self.peer = origin, address, tls_context, peer
        self.host, self.port, self.clock = parsed.hostname, parsed.port or 443, clock
        self.factory = connection_factory or _HTTPSConnection
        self.gate = threading.BoundedSemaphore(_limit(capacity, 64))
        self._lock, self._active, self._closed = threading.Lock(), set(), False

    def request(self, *, method, url, headers, body, deadline, response_limit,
                allow_chunked_response=False):
        _check(type(allow_chunked_response) is bool, 'invalid_framing')
        budget = _Budget(deadline, self.clock)
        maximum = _limit(response_limit, MAX_BODY)
        _check(type(url) is str and url.isascii() and '#' not in url
               and not any(ord(c) <= 32 or ord(c) == 127 for c in url), 'invalid_url')
        parsed = urlsplit(url)
        _check(parsed.scheme + '://' + parsed.netloc == self.origin and not parsed.fragment
               and not parsed.username and not parsed.password and len(url.encode()) <= 65536, 'route_mismatch')
        _check(method in ('GET', 'POST') and type(body) is bytes and len(body) <= MAX_BODY, 'invalid_request')
        _check(type(headers) is tuple, 'invalid_headers')
        supplied = {}
        for item in headers:
            _check(type(item) is tuple and len(item) == 2, 'invalid_headers')
            key, value = item
            _check(type(key) is str and re.fullmatch("[!#$%&'*+.^_`|~0-9A-Za-z-]+", key)
                   and type(value) is str and value.isascii()
                   and not any(ord(c) < 32 or ord(c) == 127 for c in value), 'invalid_headers')
            lower = key.lower()
            _check(lower not in supplied and lower not in
                   ('host', 'connection', 'proxy-authorization', 'proxy-connection', 'transfer-encoding', 'expect', 'upgrade'),
                   'invalid_headers')
            supplied[lower] = value
        _check(sum(len(k) + len(v) + 4 for k, v in headers) <= MAX_HEADERS, 'headers_too_large')
        _check('content-length' not in supplied or supplied['content-length'] == str(len(body)), 'invalid_framing')
        _check(supplied.get('accept-encoding', 'identity') == 'identity', 'invalid_framing')
        wire = (('Host', parsed.netloc),) + headers
        if 'content-length' not in supplied and (body or method == 'POST'):
            wire += (('Content-Length', str(len(body))),)
        wire += (('Connection', 'close'),)
        _check(self.gate.acquire(blocking=False), 'connection_capacity_full')
        connection = response = None
        diagnostic_code = None
        try:
            with self._lock:
                _check(not self._closed, 'client_closed')
                connection = self.factory(host=self.host, port=self.port, address=self.address,
                                          context=self.context, budget=budget)
                self._active.add(connection)
            connection.connect()
            peer = peer_identity(connection.sock, (self.peer,))
            budget.arm(connection.sock)
            target = (parsed.path or '/') + ('?' + parsed.query if parsed.query else '')
            connection.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
            for key, value in wire:
                connection.putheader(key, value)
            connection.endheaders(body)
            budget.remaining()
            def response_class(sock, **kw):
                bounded = _ResponseSocket(sock, budget, MAX_HEADERS + maximum + 1)
                return (_StrictChunkedResponse(bounded, maximum=maximum, **kw) if allow_chunked_response
                        else http.client.HTTPResponse(bounded, **kw))
            connection.response_class = response_class
            response = connection.getresponse()
            diagnostic_code = 'redirect_forbidden'
            _check(not 300 <= response.status < 400, 'redirect_forbidden')
            observed = tuple(response.getheaders())
            grouped = {}
            diagnostic_code = 'invalid_response_header'
            for key, value in observed:
                _check(key.lower() not in grouped and '\r' not in value and '\n' not in value,
                       'invalid_response_header')
                grouped[key.lower()] = value
            diagnostic_code = ('transfer_encoding_present' if 'transfer-encoding' in grouped else
                               'non_identity_encoding')
            chunked = allow_chunked_response and 'transfer-encoding' in grouped
            _check(chunked or 'transfer-encoding' not in grouped, 'invalid_framing')
            if chunked:
                diagnostic_code = None
                _check(response.version == 11 and 'content-length' not in grouped and
                       grouped['transfer-encoding'].strip(' \t').lower() == 'chunked', 'invalid_framing')
                # Header validation owns this decision, including OWS that the
                # stdlib's earlier begin() does not recognize as chunked.
                response.chunked, response.chunk_left, response.length = True, None, None
            diagnostic_code = 'non_identity_encoding'
            _check(grouped.get('content-encoding', 'identity') == 'identity', 'invalid_framing')
            if not chunked:
                length = grouped.get('content-length', '')
                diagnostic_code = 'content_length_invalid' if 'content-length' in grouped else 'content_length_missing'
                if length.isascii() and length.isdecimal() and len(length) <= 6 and int(length) > maximum:
                    diagnostic_code = 'content_length_over_limit'
                _check(length.isascii() and length.isdecimal() and len(length) <= 6
                       and str(int(length)) == length and 0 <= int(length) <= maximum, 'invalid_framing')
            raw = bytearray()
            diagnostic_code = None if chunked else 'incomplete_body'
            while chunked or len(raw) < int(length):
                part = response.read1(min(8192, maximum + 1 - len(raw)) if chunked else
                                      min(8192, int(length) - len(raw)))
                if chunked and not part:
                    break  # strict parser has consumed the zero chunk and final CRLF
                _check(bool(part), 'incomplete_response')
                raw.extend(part)
                _check(len(raw) <= maximum, 'input_too_large')
            budget.remaining()
            with self._lock:
                _check(not self._closed, 'client_closed')
            return HTTPSResponse(bytes(raw), response.status, observed, method, url, headers, body, peer, wire)
        except NetworkError as exc:
            if (type(exc) is NetworkError and len(exc.args) == 1 and type(exc.args[0]) is str and
                    exc.args[0] in ('redirect_forbidden', 'invalid_response_header', 'invalid_framing',
                                    'incomplete_response') and diagnostic_code is not None):
                exc.diagnostic_code = diagnostic_code
            if (type(exc) is NetworkError and response is not None and type(response.status) is int
                    and 100 <= response.status <= 599):
                exc.diagnostic_http_status = response.status
            raise
        except (OSError, ValueError):
            # close() can interrupt a file read as well as a socket operation.
            with self._lock:
                closed = self._closed
            if closed:
                raise NetworkError('client_closed') from None
            raise
        finally:
            try:
                if response is not None:
                    response.close()
            finally:
                try:
                    if connection is not None:
                        connection.abort()
                finally:
                    with self._lock:
                        self._active.discard(connection)
                    self.gate.release()

    def close(self):
        with self._lock:
            self._closed = True
            active = tuple(self._active)
        failures = []
        for connection in active:
            try:
                connection.abort()
            except OSError as exc:
                failures.append(exc)
        _check(not failures, 'client_shutdown_incomplete')


class _Writer:
    def __init__(self, raw, connection, budget, maximum):
        self.raw, self.connection, self.budget, self.left = raw, connection, budget, maximum
        self.header = bytearray()
        self.headers_done = False

    @property
    def closed(self):
        return self.raw.closed

    def write(self, value):
        size = len(value)
        if not self.headers_done:
            # HTTP headers may be fragmented across writes. Their allowance must
            # never become additional response body capacity.
            _check(len(self.header) + size <= MAX_HEADERS + self.left, 'response_too_large')
            pending = bytes(self.header) + bytes(value)
            split = pending.find(b'\r\n\r\n')
            if split < 0:
                _check(len(pending) <= MAX_HEADERS, 'headers_too_large')
                self.budget.remaining()
                self.header[:] = pending
                return size
            _check(split + 4 <= MAX_HEADERS, 'headers_too_large')
            body_size = len(pending) - split - 4
            value = pending
        else:
            body_size = size
        _check(body_size <= self.left, 'response_too_large')
        self.budget.arm(self.connection)
        result = self.raw.write(value)
        _check(result == len(value), 'incomplete_response_write')
        self.budget.remaining()
        self.header.clear()
        self.headers_done = True
        self.left -= body_size
        return size

    def flush(self):
        self.budget.arm(self.connection)
        self.raw.flush()

    def close(self):
        self.raw.close()


class _TLSServer(ThreadingHTTPServer):
    daemon_threads, block_on_close, allow_reuse_address = True, False, False

    def __init__(self, address, handler, *, context, peers, capacity, clock, request_seconds,
                 request_limit, response_limit):
        self.context, self.peers, self.clock, self.seconds = context, peers, clock, request_seconds
        self.gate = threading.BoundedSemaphore(capacity)
        self.lock, self.active, self.stopping = threading.Lock(), {}, False
        server = self

        class BoundedHandler(handler):
            rbufsize = 0

            def setup(self):
                super().setup()
                with server.lock:
                    budget, _, peer = server.active[self.connection]
                self.network_deadline, self.network_peer = budget.deadline, peer
                self.rfile = _Reader(self.rfile, self.connection, budget,
                                     request_limit + MAX_HEADERS + 65536, MAX_HEADERS + 65536)
                self.wfile = _Writer(self.wfile, self.connection, budget, response_limit)

            def parse_request(self):
                if not super().parse_request():
                    return False
                lengths = self.headers.get_all('Content-Length', [])
                _check(not self.headers.get_all('Transfer-Encoding', []) and len(lengths) <= 1,
                       'invalid_framing')
                if lengths:
                    length = lengths[0]
                    _check(length.isascii() and length.isdecimal() and len(length) <= 6
                           and str(int(length)) == length, 'invalid_framing')
                    _check(int(length) <= request_limit, 'input_too_large')
                # Parsing consumed the request line and headers. Only the body
                # allowance remains, including for handlers that stream reads.
                self.rfile.remaining_bytes = request_limit
                return True

            def handle_one_request(self):
                try:
                    return super().handle_one_request()
                finally:
                    self.close_connection = True

        super().__init__(address, BoundedHandler)

    def process_request(self, request, client_address):
        if not self.gate.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            budget = _Budget(self.clock() + self.seconds, self.clock)
            with self.lock:
                _check(not self.stopping, 'listener_closed')
                self.active[request] = (budget, None, None)
            super().process_request(request, client_address)
        except BaseException:
            with self.lock:
                self.active.pop(request, None)
            self.gate.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address):
        wrapped = None
        try:
            with self.lock:
                budget, _, _ = self.active[request]
                self.active[request] = (budget, threading.current_thread(), None)
            budget.arm(request)
            wrapped = self.context.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
            with self.lock:
                _check(not self.stopping, 'listener_closed')
                self.active[wrapped] = self.active.pop(request)
            budget.arm(wrapped)
            wrapped.do_handshake()
            peer = peer_identity(wrapped, self.peers)
            budget.remaining()
            with self.lock:
                self.active[wrapped] = (budget, threading.current_thread(), peer)
            self.finish_request(wrapped, client_address)
        except (OSError, ValueError):
            pass  # Domain HTTP handlers own responses and TokenReview denials.
        finally:
            try:
                _abort(wrapped or request)
            finally:
                with self.lock:
                    self.active.pop(request, None)
                    self.active.pop(wrapped, None)
                self.gate.release()

    def server_close(self):
        with self.lock:
            self.stopping = True
            active = tuple(self.active)
        for connection in active:
            _abort(connection)
        super().server_close()

    def wait_closed(self, timeout):
        budget = _Budget(self.clock() + timeout, self.clock)
        with self.lock:
            workers = {v[1] for v in self.active.values() if v[1] is not None}
        for worker in workers:
            worker.join(budget.remaining())
        with self.lock:
            _check(not self.active, 'listener_shutdown_incomplete')


class TLSListener:
    """Explicit start/close; construction never binds or reads credentials."""
    def __init__(self, handler, *, address, tls_context, peers, clock, capacity=4,
                 request_seconds=12, request_limit=MAX_BODY, response_limit=MAX_BODY,
                 server_factory=None):
        _context(tls_context, server=True)
        _check(type(peers) is tuple and 1 <= len(peers) <= 64
               and all(type(p) is TLSPeer for p in peers), 'peer_unavailable')
        _check(len({p.certificate_sha256 for p in peers}) == len(peers), 'ambiguous_peer')
        _check(type(address) is tuple and len(address) == 2 and type(address[0]) is str
               and type(address[1]) is int and 1 <= address[1] <= 65535, 'invalid_address')
        ipaddress.ip_address(address[0])
        _check(type(request_seconds) in (int, float) and math.isfinite(request_seconds)
               and 0 < request_seconds <= 12 and callable(clock), 'invalid_deadline')
        self.handler, self.address = handler, address
        self.options = dict(context=tls_context, peers=peers, clock=clock, capacity=_limit(capacity, 64),
                            request_seconds=request_seconds, request_limit=_limit(request_limit, MAX_BODY),
                            response_limit=_limit(response_limit, MAX_BODY))
        self.factory = server_factory or _TLSServer
        self.server = self.thread = None
        self._stop_thread, self._stop_failure = None, None
        self._lock, self._closed, self._failure = threading.Lock(), False, None

    def start(self):
        with self._lock:
            _check(not self._closed and self.server is None, 'listener_already_started_or_closed')
            self.server = self.factory(self.address, self.handler, **self.options)

            def serve():
                try:
                    self.server.serve_forever(poll_interval=0.05)
                except BaseException as exc:
                    self._failure = exc

            self.thread = threading.Thread(target=serve, name='observability-https', daemon=True)
            try:
                self.thread.start()
            except BaseException:
                self.server.server_close()
                self.server = self.thread = None
                self._closed = True
                raise
        return self

    def close(self, *, timeout=12):
        budget = _Budget(self.options['clock']() + timeout, self.options['clock'])
        with self._lock:
            self._closed = True
            server, thread = self.server, self.thread
            if server is not None and self._stop_thread is None:
                def stop():
                    try:
                        try:
                            # BaseServer.shutdown itself waits for serve_forever.
                            if thread.is_alive():
                                server.shutdown()
                        finally:
                            server.server_close()
                    except BaseException as exc:
                        self._stop_failure = exc
                self._stop_thread = threading.Thread(target=stop, name='observability-https-close', daemon=True)
                try:
                    self._stop_thread.start()
                except BaseException:
                    self._stop_thread = None
                    raise
            stopper = self._stop_thread
        if server is None:
            return
        # Keep the same owned shutdown operation after a timeout; never launch
        # another shutdown or report success while the previous one is blocked.
        stopper.join(budget.remaining())
        _check(not stopper.is_alive(), 'listener_shutdown_incomplete')
        _check(self._stop_failure is None, 'listener_shutdown_failed')
        thread.join(budget.remaining())
        _check(not thread.is_alive(), 'listener_shutdown_incomplete')
        server.wait_closed(budget.remaining())
        _check(self._failure is None, 'listener_failed')
