"""One approved, revision-bound OpenAI byte relay for a local native SDK child.

This is a model credential boundary, not isolation from administrator-trusted
Host code. Deployment egress policy must also constrain direct child traffic.
"""
from __future__ import annotations

from .lifecycle_operations import LifecycleOperations
import base64
import hmac
import http.client
from http.server import BaseHTTPRequestHandler
import ipaddress
import json
import math
import re
import secrets
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

from aiops.contracts.dsh_model_provider import ModelProviderError, ProviderRevision
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_proxy import HTTPConnectProxy
from .model_transport_requests import ModelTransportError, _Call, _Server, _close, _acquire

_REQUEST_LIMIT = 4 * 1024 * 1024
_RESPONSE_LIMIT = 16 * 1024 * 1024
# A stuck OS resolver cannot be killed. Bound outstanding resolver threads even
# across replacement transports; closing never waits for a resolver to return.
_DNS_SLOTS = threading.BoundedSemaphore(4)
_DIAGNOSTIC_PHASES = frozenset({'local', 'target', 'dns', 'tcp', 'connect', 'tls',
                              'http_send', 'http_status', 'headers', 'body', 'complete'})
_DIAGNOSTIC_CODES = frozenset({'ok', 'response_headers', 'response_limit', 'response_incomplete',
    'authentication_failed', 'rate_limited', 'timeout', 'provider_unavailable',
    'provider_rejected', 'invalid_response'})


def _resolve(host: str, port: int) -> list[str]:
    return list(dict.fromkeys(item[4][0] for item in socket.getaddrinfo(
        host, port, type=socket.SOCK_STREAM)))


class ModelTransport:
    """Public lifecycle: start, base_url/marker, and bounded idempotent close.

    resolver(host, port) may be injected for a deterministic network boundary
    test. ssl_context may supply a trusted CA but must verify chain and hostname.
    Optional deployment proxy routes only its exact external HTTPS target;
    it owns target DNS/egress. All other targets retain direct DNS/IP checks.
    socket_io supplies socket(family, type) and local getfqdn(host); the default
    is the socket module. It changes only external I/O, retaining the standard
    server's selector, request dispatch and byte parsing.
    on_result(reason) receives one trusted result per admitted relay attempt,
    before its HTTP terminal chunk/error/EOF. The callback must only record an
    in-memory result: no blocking I/O or lifecycle reentry. None means complete
    upstream HTTP response, never native turn completion. Invalid local requests
    produce no callback. Timer/close threads may deliver failure callbacks.
    diagnostics() exposes only fixed phases/codes, status and result counters;
    it is an observation, never a replacement for the result barrier.
    """

    def __init__(self, revision: ProviderRevision, approved_targets: ApprovedModelTargets,
                 *, resolver=None, ssl_context: ssl.SSLContext | None = None,
                 on_result=None, proxy: HTTPConnectProxy | None = None,
                 socket_io=None, start_thread=None, operations=None) -> None:
        self.operations = operations or LifecycleOperations()
        approved_targets.require_allowed(revision.endpoint, revision.endpoint_scope)
        self._revision, self._policy = revision, approved_targets
        if proxy is not None and not isinstance(proxy, HTTPConnectProxy):
            raise TypeError('proxy must be HTTPConnectProxy')
        self._proxy = proxy if proxy is not None and proxy.applies_to(
            revision.endpoint, revision.endpoint_scope) else None
        if on_result is not None and not callable(on_result):
            raise TypeError('on_result must be callable')
        if start_thread is not None and not callable(start_thread):
            raise TypeError('start_thread must be callable')
        self._start_thread = start_thread if start_thread is not None else lambda worker: worker.start()
        self._on_result = on_result
        self._url = urlsplit(revision.endpoint)
        self._host = self._url.hostname.encode('idna').decode('ascii')
        self._port = self._url.port or (443 if self._url.scheme == 'https' else 80)
        self._timeout = float(revision.timeout_seconds)
        if not math.isfinite(self._timeout) or not 0 < self._timeout <= 300:
            raise ValueError('Model timeout must be in (0, 300] seconds')
        if (not revision.model or not revision.api_key
                or any(ord(c) < 32 or ord(c) > 126 for c in revision.api_key)):
            raise ValueError('Invalid model credential or model identifier')
        self._resolver = resolver or _resolve
        self._socket_io = socket if socket_io is None else socket_io
        self._tls = ssl_context or ssl.create_default_context()
        if not self._tls.check_hostname or self._tls.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError('TLS certificate and hostname verification are required')
        self.marker = secrets.token_urlsafe(32)
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._cleanup_lock = threading.Lock()
        self._workers = {}
        self._failure = None
        self._ready = False
        self._server = self._thread = None
        self._calls: dict[socket.socket, _Call] = {}
        self._results = threading.Condition()
        self._pending_results = 0
        self._execution_deadline = None
        self._admission_closed = False
        self._admitted_exact = 0
        self._admitted_results = self._finished_results = self._complete_results = 0
        self._diagnostic = None
        self._diagnostic_failed = False
        self._image_lock = threading.Lock()
        self._required_images, self._image_responses, self._image_error = 0, 0, None

    def begin_turn(self, required_images: int, *, execution_deadline=None) -> None:
        """Freeze one slot's image requirement; no history or budget persistence."""
        if type(required_images) is not int or required_images < 0:
            raise ValueError('Invalid image requirement')
        with self._image_lock:
            self._required_images, self._image_responses, self._image_error = required_images, 0, None
        with self._results:
            self._execution_deadline = execution_deadline

    def classify_stop(self):
        """Seal this E and fix every admitted result before native cancellation.

        No observer, cleanup lock or socket I/O belongs to this gate. Returning
        normally certifies classification only, never delivery or quiescence.
        """
        budget = self.operations.current_deadline()
        if budget is None:
            raise RuntimeError('Stop classification requires the caller deadline')
        for lock in (self._results, self._lock):
            budget.check()
            if not lock.acquire(timeout=budget.remaining()):
                raise ModelTransportError('model_transport_close_incomplete', 503)
            try:
                budget.check()
                if lock is self._results:
                    self._admission_closed = True
                else:
                    calls = tuple(call for call in self._calls.values() if call is not None)
            finally:
                lock.release()
        errors = []
        for call in calls:
            try:
                # Inspect admitted only under its result lock: admit may still
                # be completing after the admission gate was sealed.
                call.classify_stop(budget)
            except BaseException as error:
                errors.append(error)
        if errors:
            raise BaseExceptionGroup('Turn result classification is incomplete', errors)
        budget.check()

    def stop_turn(self):
        """Seal admission before interrupting this transport's owned requests."""
        self.seal_turn()
        with self._lock:
            calls = tuple(call for call in self._calls.values() if call is not None)
        deadline = self.operations.current_deadline()
        errors = []
        for call in calls:
            errors.extend(call.abort(deadline.work_until if deadline else None, local_cancel=True))
        if errors:
            raise BaseExceptionGroup('Turn request cancellation is incomplete', errors)

    def seal_turn(self):
        with self._results:
            self._admission_closed = True

    def sealed_results(self):
        """Exact counts, never the saturating public diagnostics."""
        with self._results:
            return {'admission_closed': self._admission_closed,
                    'admitted': self._admitted_exact, 'pending': self._pending_results}

    def image_delivery(self) -> dict | None:
        with self._image_lock:
            if not self._required_images:
                return None
            state = 'failed' if self._image_error else 'complete' if self._image_responses else 'unknown'
            return {'state': state, 'error_code': self._image_error}

    def _image_failure(self, code: str) -> None:
        with self._image_lock:
            if self._required_images and self._image_error is None:
                self._image_error = code if code in {
                    'model_request_too_large', 'image_input_unsupported', 'image_delivery_incomplete',
                } else 'image_delivery_failed'

    def _validate_images(self, value: dict) -> None:
        count = 0
        messages = value.get('messages', [])
        if not isinstance(messages, list):
            raise ModelTransportError('image_delivery_incomplete', 409)
        for message in messages:
            content = message.get('content', []) if isinstance(message, dict) else []
            texts = [content] if isinstance(content, str) else [block.get('text', '')
                for block in content if isinstance(block, dict) and block.get('type') == 'text'] if isinstance(content, list) else []
            if self._required_images and any(isinstance(text, str) and re.search(
                    r'image omitted (because this model accepts text only|to fit request image limits)', text, re.I) for text in texts):
                raise ModelTransportError('image_delivery_incomplete', 409)
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or block.get('type') != 'image_url':
                    continue
                url = block.get('image_url', {}).get('url') if isinstance(block.get('image_url'), dict) else None
                if not isinstance(url, str) or not re.fullmatch(r'data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/]+={0,2}', url):
                    raise ModelTransportError('image_delivery_incomplete', 409)
                try:
                    if not base64.b64decode(url.partition(',')[2], validate=True):
                        raise ValueError('Empty image')
                except ValueError:
                    raise ModelTransportError('image_delivery_incomplete', 409) from None
                count += 1
        if count and not self._revision.image_input_supported:
            raise ModelTransportError('image_input_unsupported', 409)
        with self._image_lock:
            if count != self._required_images:
                raise ModelTransportError('image_delivery_incomplete', 409)

    def wait_for_results(self, timeout_seconds: float) -> bool:
        """Wait for already-admitted HTTP results, without starting work.

        SSE consumers can terminate at [DONE] before HTTP EOF. After an exact
        native turn terminal the caller uses this barrier before its callback
        snapshot. True does not prove any request occurred or a native success;
        false is an incomplete observation and must never authorize replay.
        """
        if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
            raise ValueError('Result wait requires a finite nonnegative timeout')
        with self._results:
            return self._results.wait_for(lambda: self._pending_results == 0, timeout_seconds)

    def _result_started(self) -> None:
        with self._results:
            if (self._admission_closed or self._execution_deadline is not None
                    and self._execution_deadline.clock() >= self._execution_deadline.expires_at - 320):
                raise ModelTransportError('model_turn_stopped', 409)
            self._pending_results += 1
            self._admitted_exact += 1
            self._admitted_results = min(self._admitted_results + 1, 999)

    def diagnostics(self) -> dict:
        """Snapshot the first failed result, otherwise the last complete result.

        Counts saturate at 999. No request/response bytes,
        peer addresses, headers or exception text enter the result owner.
        """
        with self._results:
            return {**(self._diagnostic or {'phase': None, 'status': None, 'code': None}),
                    'admitted': min(self._admitted_results, 999),
                    'finished': min(self._finished_results, 999),
                    'complete': min(self._complete_results, 999)}

    def _result_finished(self, reason, *, diagnostic=(None, None, None)) -> None:
        try:
            try:
                phase, status, detail = diagnostic
                code = detail or reason or 'ok'
                value = {'phase': phase if type(phase) is str and phase in _DIAGNOSTIC_PHASES else None,
                         'status': status if type(status) is int and 100 <= status <= 599 else None,
                         'code': code if type(code) is str and code in _DIAGNOSTIC_CODES else None}
                with self._results:
                    self._finished_results = min(self._finished_results + 1, 999)
                    self._complete_results = min(self._complete_results + int(reason is None), 999)
                    if not self._diagnostic_failed:
                        self._diagnostic = value
                        self._diagnostic_failed = reason is not None
            except Exception:
                pass  # Observation failure cannot suppress the trusted callback.
            if reason is None:
                with self._image_lock:
                    self._image_responses += 1
            else:
                self._image_failure('image_delivery_failed')
            if self._on_result is not None:
                self._on_result(reason)
        finally:
            with self._results:
                self._pending_results -= 1
                self._results.notify_all()

    @property
    def base_url(self) -> str:
        if not self._ready:
            raise RuntimeError('Model transport has not started')
        return f'http://127.0.0.1:{self._server.server_port}/v1'

    def _check_open(self) -> None:
        self.operations.check()
        if self._closed.is_set():
            raise ModelTransportError('model_transport_closed', 503)

    def _fail(self, error) -> None:
        self._closed.set()
        if self._failure is None:
            self._failure = error

    def _reap_workers(self) -> None:
        # Caller holds _lock. join(0) never waits for a worker needing this lock.
        for worker, attempted in tuple(self._workers.items()):
            if attempted.is_set() and worker.ident is not None and worker is not threading.current_thread():
                try:
                    worker.join(0)
                except RuntimeError:
                    # A late real start may have set ident before its start event.
                    # No successful join means the same attempt stays unknown.
                    continue
                if not worker.is_alive():
                    del self._workers[worker]
        for request, call in tuple(self._calls.items()):
            if (call is not None and not call.slot_owned and not call.sockets
                    and call.timer not in self._workers and call.worker not in self._workers):
                del self._calls[request]

    def _launch(self, worker) -> bool:
        attempted = threading.Event()
        with self._lock:
            if self._closed.is_set():
                return False
            self._reap_workers()
            self._workers[worker] = attempted
        try:
            self._start_thread(worker)
        except BaseException as error:
            self._fail(error)
            raise
        finally:
            attempted.set()
        return True

    def start(self) -> None:
        error = None
        deadline = self.operations.deadline(30)
        if not _acquire(self._cleanup_lock, deadline.work_until):
            raise ModelTransportError("model_transport_close_incomplete", 503)
        try:
            self._check_open()
            if self._ready:
                return
            try:
                with self.operations.scope(deadline):
                    self.operations.call(self, "server-acquire", lambda: _Server(self, _Handler))
                self._check_open()
                self._thread = threading.Thread(target=self._serve, daemon=True,
                                                name='dsh-model-transport')
                self._launch(self._thread)
                self._check_open()
                self._ready = True
            except BaseException as failure:
                self._fail(failure)
                error = failure
        finally:
            self._cleanup_lock.release()
        if error is not None:
            try:
                self.close()
            except BaseException as cleanup:
                # Keep the original public startup error without a cause cycle.
                if isinstance(cleanup.__cause__, BaseExceptionGroup):
                    remaining = [e for e in cleanup.__cause__.exceptions if e is not error]
                    cleanup = ModelTransportError('model_transport_close_incomplete', 503)
                    if remaining:
                        cleanup.__cause__ = BaseExceptionGroup('Transport cleanup failed', remaining)
                raise error from BaseExceptionGroup('Transport startup cleanup failed', [cleanup])
            raise error

    def _serve(self) -> None:
        try:
            while not self._closed.is_set():
                self._server.handle_request()
        except BaseException as error:
            self._fail(error)

    def close(self, *, timeout_seconds=0.5) -> None:
        """Close local resources; incomplete ownership raises and remains retryable.

        None is not native completion, child exit, flush, or an owner fence.
        Synchronous external cleanup and callbacks must return; Python cannot
        interrupt them. Lock waits and all real worker joins share one deadline.
        """
        if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
            raise ValueError('Close requires a finite nonnegative timeout')
        with self.operations.scope(self.operations.cleanup_deadline(timeout_seconds), cleanup=True) as budget:
            deadline = budget.work_until
            self._closed.set()
            if self.operations.snapshot(self)["running"]:
                raise ModelTransportError('model_transport_close_incomplete', 503)
            errors = []
            incomplete = False
            if not _acquire(self._cleanup_lock, deadline):
                raise ModelTransportError('model_transport_close_incomplete', 503)
            try:
                if not _acquire(self._lock, deadline):
                    raise ModelTransportError('model_transport_close_incomplete', 503)
                try:
                    server, calls = self._server, tuple(self._calls.items())
                finally:
                    self._lock.release()
                if server is not None:
                    try:
                        with self.operations.scope(self.operations.cleanup_deadline(timeout_seconds), cleanup=True):
                            self.operations.call(server.socket, "socket-close", lambda: _close(server.socket))
                    except BaseException as error:
                        errors.append(error)
                for request, call in calls:
                    if call is not None:
                        errors.extend(call.abort(deadline))
                    else:
                        try:
                            with self.operations.scope(self.operations.cleanup_deadline(timeout_seconds), cleanup=True):
                                self.operations.call(request, "socket-close", lambda: _close(request))
                        except BaseException as error:
                            errors.append(error)
                        else:
                            if _acquire(self._lock, deadline):
                                try:
                                    self._calls.pop(request, None)
                                finally:
                                    self._lock.release()
                            else:
                                incomplete = True
                if not _acquire(self._lock, deadline):
                    raise ModelTransportError('model_transport_close_incomplete', 503)
                try:
                    workers = tuple(self._workers.items())
                finally:
                    self._lock.release()
                for worker, attempted in workers:
                    if (not attempted.is_set() or worker.ident is None
                            or worker is threading.current_thread()):
                        incomplete = True
                        continue
                    try:
                        worker.join(timeout=max(0, deadline - time.monotonic()))
                        incomplete |= worker.is_alive()
                    except BaseException as error:
                        errors.append(error)
                if not _acquire(self._lock, deadline):
                    raise ModelTransportError('model_transport_close_incomplete', 503)
                try:
                    self._reap_workers()
                    incomplete |= bool(self._workers or self._calls)
                finally:
                    self._lock.release()
                if errors or incomplete:
                    failure = ModelTransportError('model_transport_close_incomplete', 503)
                    if self._failure is not None:
                        errors.append(self._failure)
                    if errors:
                        raise failure from BaseExceptionGroup('Transport cleanup failed', errors)
                    raise failure
            finally:
                self._cleanup_lock.release()

    def _addresses(self, call: _Call) -> list:
        if not _DNS_SLOTS.acquire(blocking=False):
            raise ModelTransportError('provider_unavailable', 503)
        done, result = threading.Event(), []

        def resolve() -> None:
            try:
                self._check_open()
                result.append(self._resolver(self._host, self._port))
            except Exception:
                result.append(None)
            finally:
                _DNS_SLOTS.release()
                done.set()

        worker = threading.Thread(target=resolve, daemon=True, name='dsh-model-dns')
        if not self._launch(worker):
            _DNS_SLOTS.release()
            self._check_open()
        while not done.wait(min(0.05, call.remaining())):
            pass
        call.remaining()
        try:
            addresses = [ipaddress.ip_address(value) for value in result[0]]
        except (TypeError, ValueError):
            raise ModelTransportError('provider_unavailable') from None
        if not addresses:
            raise ModelTransportError('provider_unavailable')
        for address in addresses:
            scoped = ('%' in str(address) or address.is_multicast or address.is_unspecified)
            if self._revision.endpoint_scope == 'external':
                allowed = address.is_global
            else:
                allowed = address.is_private or address.is_loopback or address.is_link_local
            if scoped or not allowed:
                raise ModelTransportError('model_dns_scope_rejected')
        return addresses

    def _upstream(self, call: _Call, body: bytes):
        self._check_open()
        call.diagnostic = ('target', None, None)
        self._policy.require_allowed(self._revision.endpoint, self._revision.endpoint_scope)
        # No implicit retries: even a connect failure does not select another IP.
        call.diagnostic = ('dns', None, None)
        address = self._proxy.address if self._proxy else self._addresses(call)[0]
        call.diagnostic = ('tcp', None, None)
        self._check_open()
        sock = self._socket_io.socket(
            socket.AF_INET6 if address.version == 6 else socket.AF_INET, socket.SOCK_STREAM)
        call.add(sock)
        sock.settimeout(call.remaining())
        self._check_open()
        sock.connect((str(address), self._proxy.port if self._proxy else self._port))
        if self._proxy:
            call.diagnostic = ('connect', None, None)
            self._proxy.tunnel(sock, self._host, self._port, call.remaining)
        if self._url.scheme == 'https':
            call.diagnostic = ('tls', None, None)
            sock = self._tls.wrap_socket(sock, server_hostname=self._host,
                                         do_handshake_on_connect=False)
            call.add(sock)
            sock.settimeout(call.remaining())
            sock.do_handshake()
        authority = f'[{self._host}]' if ':' in self._host else self._host
        if self._port != (443 if self._url.scheme == 'https' else 80):
            authority += f':{self._port}'
        connection = http.client.HTTPConnection(self._host, self._port,
                                                timeout=call.remaining())
        connection.sock = sock  # established direct socket or verified TLS tunnel
        call.diagnostic = ('http_send', None, None)
        self._check_open()
        connection.request('POST', self._url.path + '/chat/completions', body=body,
                           headers={'Host': authority, 'Content-Type': 'application/json',
                                    'Accept': 'text/event-stream, application/json',
                                    'Accept-Encoding': 'identity', 'Connection': 'close',
                                    'Authorization': 'Bearer ' + self._revision.api_key})
        sock.settimeout(call.remaining())
        call.diagnostic = ('http_status', None, None)
        return connection, connection.getresponse()


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'ModelTransport'

    def log_message(self, *args) -> None:
        pass  # Never log headers, model bodies, or provider errors.

    def send_error(self, code, message=None, explain=None) -> None:
        self._error(code, 'model_request_rejected')

    def handle_expect_100(self) -> bool:
        self._error(417, 'model_request_rejected')
        return False

    def _error(self, status: int, code: str) -> None:
        self.close_connection = True
        body = json.dumps({'error': {'type': 'model_transport_error',
                                    'code': code, 'message': code}}).encode()
        try:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def _body(self, transport: ModelTransport) -> bytes:
        if self.path != '/v1/chat/completions':
            raise ModelTransportError('model_request_rejected', 404)
        for header in ('Host', 'Authorization', 'Content-Length', 'Content-Type'):
            if len(self.headers.get_all(header, [])) != 1:
                raise ModelTransportError('model_request_rejected', 400)
        if self.headers['Host'] != f'127.0.0.1:{self.server.server_port}':
            raise ModelTransportError('model_request_rejected', 403)
        if not hmac.compare_digest(self.headers['Authorization'].encode(),
                                   ('Bearer ' + transport.marker).encode()):
            raise ModelTransportError('model_authentication_failed', 401)
        self._authenticated_request = True
        if (any(name in self.headers for name in ('Transfer-Encoding', 'Expect', 'Content-Encoding'))
                or self.headers['Content-Type'].split(';')[0].strip().lower() != 'application/json'
                or re.fullmatch(r'[0-9]{1,8}', self.headers['Content-Length']) is None):
            raise ModelTransportError('model_request_rejected', 400)
        length = int(self.headers['Content-Length'])
        if not 0 < length <= _REQUEST_LIMIT:
            raise ModelTransportError('model_request_too_large', 413)
        body = self.rfile.read(length)
        if len(body) != length:
            raise ModelTransportError('model_request_rejected', 400)
        try:
            value = json.loads(body, object_pairs_hook=_object)
        except (ValueError, RecursionError):
            raise ModelTransportError('model_request_rejected', 400) from None
        if not isinstance(value, dict) or value.get('model') != transport._revision.model:
            raise ModelTransportError('model_revision_mismatch', 409)
        transport._validate_images(value)
        return body

    def do_POST(self) -> None:
        transport = self.server.transport
        call = transport._calls[self.connection]
        upstream, started = None, False
        reason = 'provider_unavailable'
        self._authenticated_request = False
        self.close_connection = True
        try:
            body = self._body(transport)
            call.admit(transport)
            upstream, response = transport._upstream(call, body)
            call.diagnostic = ('headers', response.status, None)
            if 300 <= response.status < 400:
                call.report('provider_rejected')
                raise ModelTransportError('model_redirect_rejected')
            if not 200 <= response.status < 300:
                code, status = {401: ('authentication_failed', 401),
                                403: ('authentication_failed', 403),
                                408: ('timeout', 504),
                                429: ('rate_limited', 429)}.get(response.status,
                                    ('provider_unavailable' if response.status >= 500
                                     else 'provider_rejected', 502))
                call.report(code)
                raise ModelTransportError(code, status)
            content_type = response.getheader('Content-Type', '')
            lengths = response.headers.get_all('Content-Length', [])
            transfers = response.headers.get_all('Transfer-Encoding', [])
            if (len(response.headers.get_all('Content-Type', [])) != 1
                    or content_type.split(';')[0].strip().lower() not in {
                        'text/event-stream', 'application/json'}
                    or response.getheader('Content-Encoding', 'identity') != 'identity'
                    or len(lengths) > 1 or len(transfers) > 1 or (lengths and transfers)
                    or (transfers and transfers[0].lower() != 'chunked')
                    or (lengths and re.fullmatch(r'[0-9]+', lengths[0]) is None)):
                call.report('invalid_response')
                raise ModelTransportError('model_response_rejected')
            if lengths and int(lengths[0]) > _RESPONSE_LIMIT:
                call.report('invalid_response')
                raise ModelTransportError('model_response_too_large')
            self.send_response(response.status)
            self.send_header('Content-Type', content_type.split(';')[0].strip().lower())
            self.send_header('Transfer-Encoding', 'chunked')
            self.send_header('Connection', 'close')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            started, total = True, 0
            call.diagnostic = ('body', response.status, None)
            while True:
                call.remaining()
                data = response.read1(65536)
                if not data:
                    if response.length not in (None, 0):
                        call.report('provider_unavailable')
                        raise ModelTransportError('model_response_incomplete')
                    break
                total += len(data)
                if total > _RESPONSE_LIMIT:
                    call.report('invalid_response')
                    raise ModelTransportError('model_response_too_large')
                self.wfile.write(f'{len(data):x}\r\n'.encode() + data + b'\r\n')
                self.wfile.flush()
            call.diagnostic = ('complete', response.status, None)
            reason = call.report(None)
            if reason is None:
                self.wfile.write(b'0\r\n\r\n')
        except ModelProviderError:
            reason = 'provider_rejected'
            call.report(reason)
            if not started:
                self._error(403, 'model_target_not_allowed')
        except ModelTransportError as exc:
            call.diagnostic = (*call.diagnostic[:2], {
                'model_response_rejected': 'response_headers',
                'model_response_too_large': 'response_limit',
                'model_response_incomplete': 'response_incomplete'}.get(exc.code))
            if self._authenticated_request:
                transport._image_failure(exc.code)
            if exc.code in {'authentication_failed', 'rate_limited', 'timeout',
                            'provider_unavailable', 'provider_rejected'}:
                reason = exc.code
            elif exc.code in {'model_response_rejected', 'model_response_too_large'}:
                reason = 'invalid_response'
            elif exc.code in {'model_redirect_rejected', 'model_dns_scope_rejected'}:
                reason = 'provider_rejected'
            if reason == 'timeout' and call.cancelled.is_set() and time.monotonic() < call.deadline:
                reason = 'provider_unavailable'  # explicit close, not a deadline
            call.report(reason)
            if not started:
                self._error(exc.status, exc.code)
        except ssl.SSLError:
            reason = 'provider_unavailable' if started else 'provider_rejected'
            call.report(reason)
            if not started:
                self._error(502, 'provider_rejected')
        except TimeoutError:
            reason = 'timeout'
            call.report(reason)
            if not started:
                self._error(504, 'timeout')
        except (OSError, http.client.HTTPException, ValueError):
            timed_out = time.monotonic() >= call.deadline
            reason = 'timeout' if timed_out else 'provider_unavailable'
            call.report(reason)
            if not started:
                self._error(504 if timed_out else 502,
                            'timeout' if timed_out else 'provider_unavailable')
        finally:
            call.report(reason)
            if upstream is not None:
                upstream.close()
            # On stream failure omit the final HTTP chunk: a partial model
            # response must not be represented as successful complete output.
