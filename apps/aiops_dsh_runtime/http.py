"""Internal HTTP adapter. Only the health probe is unsigned."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .lifecycle_operations import LifecycleOperations
from .lifecycle_budget import DeadlineExpired
import json
import re
import socket
import threading
from urllib.parse import parse_qs, unquote, urlsplit

from aiops.contracts.dsh import MAX_MESSAGE_INPUT_BYTES, canonical_json, validate
from aiops.contracts.dsh_change_planning import MAX_PLANNING_INPUT_BYTES
from aiops.security.request_signature import SignatureError
from .service import RuntimeErrorResponse
from .web_routing import WebRouteError


class RuntimeHTTPServer(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = False

    def __init__(self, address, service, verifier, *, tls_context, model_provider=None, operations=None,
                 web_transport=None, web_grants=None, web_router=None):
        self.operations = operations or LifecycleOperations()
        self._requests = {}
        self._requests_lock = threading.Lock()
        self._stopping = threading.Event()
        self.service, self.verifier = service, verifier
        self.model_provider = model_provider
        self.web_transport = web_transport
        self.web_grants = web_grants
        self.web_router = web_router
        self._tls_context = tls_context
        self._connections = threading.BoundedSemaphore(32)
        super().__init__(address, RuntimeHandler)

    def process_request(self, request, client_address):
        if self._stopping.is_set() or not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        with self._requests_lock:
            stopped = self._stopping.is_set()
            if not stopped:
                self._requests = {r: t for r, t in self._requests.items() if t is None or t.is_alive()}
                self._requests[request] = None
        if stopped:
            self._connections.release()
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address):
        with self._requests_lock:
            self._requests[request] = threading.current_thread()
        try:
            if self._stopping.is_set():
                self.shutdown_request(request)
                return
            if self._tls_context is not None:
                # The listening socket stays plain. A peer which never sends a
                # full ClientHello must not hold serve_forever's accept loop.
                request.settimeout(3)
                wrapped = None
                try:
                    wrapped = self._tls_context.wrap_socket(
                        request, server_side=True, do_handshake_on_connect=False,
                    )
                    wrapped.do_handshake()
                except OSError:
                    (wrapped if wrapped is not None else request).close()
                    return
                request = wrapped
                with self._requests_lock:
                    self._requests[wrapped] = threading.current_thread()
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()

    def server_close(self):
        deadline = self.operations.cleanup_deadline(20)
        with self._requests_lock:
            self._stopping.set()
            requests = tuple(self._requests.items())
        with self.operations.scope(deadline, cleanup=True):
            for request, worker in requests:
                self.operations.call(request, "http-close", lambda r=request: self._close_connection(r), wait=False)
            self.operations.call(self, "listener-close", super().server_close)
            for request, worker in requests:
                self.operations.call(request, "http-close", lambda r=request: self._close_connection(r))
                if worker is not None and worker is not threading.current_thread():
                    worker.join(deadline.remaining())
                if worker is None or worker.is_alive():
                    raise DeadlineExpired("HTTP worker remains running")

    @staticmethod
    def _close_connection(request):
        # makefile() readers retain the fd after close(); wake active tunnels
        # before joining their request workers within the existing budget.
        try:
            request.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        request.close()


class RuntimeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AIOpsDshRuntime"

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *_args):
        # Do not log raw path/query, input text, signature headers or credentials.
        pass

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_PUT(self):
        self._handle()

    def do_DELETE(self):
        self._handle()

    def _handle(self):
        try:
            if self.command == "GET" and self.path == "/internal/v1/health":
                health = self.server.service.health()
                self._respond(200 if health["ready"] else 503, health)
                return
            if self.headers.get("Transfer-Encoding"):
                raise RuntimeErrorResponse(400, "invalid_request", "Chunked input is unsupported")
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) > 1 or (lengths and not re.fullmatch(r"[0-9]+", lengths[0])):
                raise RuntimeErrorResponse(400, "invalid_request", "Invalid content length")
            length = int(lengths[0]) if lengths else 0
            if length > MAX_MESSAGE_INPUT_BYTES:
                raise RuntimeErrorResponse(400, "invalid_request", "Runtime input exceeds size limit")
            body = self.rfile.read(length)
            if len(body) != length:
                raise RuntimeErrorResponse(400, "invalid_request", "Incomplete runtime input")
            for name in ("Key-Id", "Timestamp", "Nonce", "Runtime-Epoch", "Signature"):
                if len(self.headers.get_all("X-AIOps-" + name, [])) != 1:
                    raise RuntimeErrorResponse(401, "unauthorized", "Missing or duplicate authentication header")
            web_request = self.path.startswith('/internal/v1/dsh-web/') and (
                self.server.web_router is not None or
                (self.path == '/internal/v1/dsh-web/grants' and self.server.web_grants is not None))
            epoch = (self.server.service.web_epoch() if web_request
                     else self.server.service.health()["runtime_epoch"])
            role = self.server.verifier.verify(self.command, self.path, self.headers, body, runtime_epoch=epoch)
            if self.path == '/internal/v1/dsh-web/grants' and self.server.web_grants is not None:
                if role != 'gateway':
                    raise RuntimeErrorResponse(403, 'forbidden_service_role', 'Service role is not permitted')
                if self.command != 'POST' or self.headers.get_content_type() != 'application/json':
                    raise ValueError('Invalid grant update')
                self._respond(200, self.server.web_grants.update(json.loads(body, object_pairs_hook=_unique_object)))
                return
            if self.path.startswith('/internal/v1/dsh-web/') and self.server.web_router is not None:
                if role != 'gateway':
                    raise RuntimeErrorResponse(403, 'forbidden_service_role', 'Service role is not permitted')
                principal_headers = {}
                if (self.server.web_grants is not None and re.fullmatch(
                        r'/internal/v1/dsh-web/routes/(?:shell|session/[^/]+)/[^/]+/dsh/.*', self.path)):
                    for name in ('X-AIOps-Principal', 'X-AIOps-Principal-Sig', 'X-AIOps-Body-Sha256'):
                        if len(self.headers.get_all(name, [])) != 1:
                            raise RuntimeErrorResponse(401, 'unauthorized', 'Missing or duplicate principal header')
                        principal_headers[name] = self.headers[name]
                self.server.web_router.handle(self, body, trusted_headers=principal_headers, runtime_epoch=epoch)
                return
            if self.path.startswith('/dsh/') and self.server.web_transport is not None:
                if role != 'gateway':
                    raise RuntimeErrorResponse(403, 'forbidden_service_role', 'Service role is not permitted')
                principal_headers = {}
                if self.server.web_grants is not None:
                    for name in ('X-AIOps-Principal', 'X-AIOps-Principal-Sig', 'X-AIOps-Body-Sha256'):
                        if len(self.headers.get_all(name, [])) != 1:
                            raise RuntimeErrorResponse(401, 'unauthorized', 'Missing or duplicate principal header')
                        principal_headers[name] = self.headers[name]
                self.server.web_transport.forward(self, body, trusted_headers=principal_headers)
                return
            status, payload = self._dispatch(body, role)
            self._respond(status, payload)
        except SignatureError as exc:
            self._respond(exc.status, RuntimeErrorResponse(exc.status, exc.code, exc.message).payload())
        except WebRouteError as exc:
            self._respond(exc.status, RuntimeErrorResponse(exc.status, exc.code, 'DSH route must be resolved again').payload())
        except RuntimeErrorResponse as exc:
            self._respond(exc.status, exc.payload())
        except (ValueError, UnicodeError, RecursionError, OverflowError):
            self._respond(400, {"error": {"code": "invalid_request", "message": "Invalid runtime request"}})
        except Exception:
            self._respond(503, {"error": {"code": "runtime_unavailable", "message": "Native runtime is unavailable"}})

    def _dispatch(self, body, role):
        url = urlsplit(self.path)
        if self.server.model_provider is not None and url.path.startswith("/internal/v1/model-provider"):
            if url.query:
                raise ValueError("Management query parameters are unsupported")
            if body and self.headers.get_content_type() != "application/json":
                raise ValueError("content type")
            value = json.loads(body, object_pairs_hook=_unique_object, parse_constant=_invalid_constant) if body else None
            result = self.server.model_provider.dispatch(self.command, url.path, value, role=role)
            if result is not None:
                return result
        if role != "gateway":
            raise RuntimeErrorResponse(403, "forbidden_service_role", "Service role is not permitted")
        match = re.fullmatch(r"/internal/v1/sessions/([^/]+)(?:/(inputs|history|trace|change-plan-result|cancel))?", url.path)
        if not match:
            raise RuntimeErrorResponse(404, "not_found", "Runtime resource not found")
        native_id, resource = unquote(match[1], errors="strict"), match[2]
        if not native_id.strip() or len(native_id) > 200 or "/" in native_id:
            raise ValueError("native ID")
        query = parse_qs(url.query, keep_blank_values=True, strict_parsing=True)
        if any(len(v) != 1 for v in query.values()):
            raise ValueError("duplicate query")
        service = self.server.service
        if self.command == "POST" and resource == "cancel" and not query:
            if self.headers.get_content_type() != "application/json":
                raise ValueError("content type")
            value = json.loads(body, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
            return 200, service.cancel(native_id, value)
        if self.command == "POST" and resource == "inputs" and not query:
            if self.headers.get_content_type() != "application/json":
                raise ValueError("content type")
            value = json.loads(body, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
            if isinstance(value, dict) and value.get("purpose") == "change_plan" and len(body) > MAX_PLANNING_INPUT_BYTES:
                raise RuntimeErrorResponse(413, "planning_input_too_large", "Planning input exceeds size limit")
            if isinstance(value, dict) and "tool_grant" in value:
                grant = validate("DshToolGrant", value.pop("tool_grant"))
                return service.submit(native_id, value, tool_grant=grant)
            return service.submit(native_id, value)
        if self.command != "GET" or body:
            raise RuntimeErrorResponse(400, "invalid_request", "Unsupported runtime method")
        if resource is None and not query:
            return 200, service.view(native_id)
        if resource == "change-plan-result" and not query:
            return 200, service.change_plan_result(native_id)
        if resource == "history" and not set(query) - {"after", "limit"}:
            limit = _integer(query.get("limit", ["50"])[0], 1, 100)
            return 200, service.history(native_id, after=query.get("after", [None])[0], limit=limit)
        if resource == "trace" and not set(query) - {"event_seq"}:
            event_seq = _integer(query["event_seq"][0], 0, 2**53 - 1) if "event_seq" in query else None
            return 200, service.trace(native_id, event_seq=event_seq)
        raise RuntimeErrorResponse(400, "invalid_request", "Unknown runtime fields")

    def _respond(self, status, payload):
        data = canonical_json(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True


def _integer(value, minimum, maximum):
    if not re.fullmatch(r"[0-9]+", value) or not minimum <= int(value) <= maximum:
        raise ValueError("invalid integer")
    return int(value)


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON field")
        value[key] = item
    return value


def _invalid_constant(_value):
    raise ValueError("nonfinite JSON")
