"""Dedicated TLS-only tool callback listener; never mounted on public API."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import ssl
import threading
import time
import uuid

from cryptography.hazmat.primitives.serialization import load_pem_public_key

from aiops.contracts.dsh import canonical_json, validate
from aiops.contracts.dsh_tool_proxy import (
    ERRORS, MAX_CALLBACK_CONNECTIONS, MAX_TOOL_REQUEST_BYTES, TOOL_CALLBACK_PATH, GATEWAY_HANDLER_TIMEOUT_SECONDS,
)
from aiops.security.request_signature import RequestVerifier, SignatureError
from .tool_access import ToolAccessError


class _DeadlineReader:
    """Make every header/body read share the connection's absolute deadline."""

    def __init__(self, raw, connection, deadline, *, clock=time.monotonic):
        self._raw, self._connection, self._deadline, self._clock = raw, connection, deadline, clock

    def _before_read(self):
        remaining = self._deadline - self._clock()
        if remaining <= 0:
            raise TimeoutError("request deadline exceeded")
        self._connection.settimeout(remaining)

    def readline(self, limit=-1):
        if limit == 0:
            return b""
        value = bytearray()
        while limit < 0 or len(value) < limit:
            self._before_read()
            chunk = self._raw.read(1)
            if not chunk:
                break
            value.extend(chunk)
            if chunk.endswith(b"\n"):
                break
        return bytes(value)

    def read(self, size=-1):
        if size == 0:
            return b""
        value = bytearray()
        while size < 0 or len(value) < size:
            self._before_read()
            requested = 8192 if size < 0 else min(8192, size - len(value))
            # BufferedReader.read(n) can perform arbitrarily many recv calls
            # while a peer drips bytes. read1 performs at most one raw read.
            chunk = self._raw.read1(requested)
            if not chunk:
                break
            value.extend(chunk)
        return bytes(value)

    def close(self):
        self._raw.close()


class ToolCallbackHTTPServer(ThreadingHTTPServer):
    daemon_threads, block_on_close = True, False

    def __init__(self, address, tool_access, verifier, *, tls_context):
        if tls_context is None:
            raise ValueError("Tool callback TLS is required")
        self.tool_access, self.verifier, self.tls_context = tool_access, verifier, tls_context
        self._connections = threading.BoundedSemaphore(MAX_CALLBACK_CONNECTIONS)
        self._invocations = threading.BoundedSemaphore(MAX_CALLBACK_CONNECTIONS)
        self._executor = ThreadPoolExecutor(max_workers=MAX_CALLBACK_CONNECTIONS, thread_name_prefix="dsh-tool-handler")
        super().__init__(address, ToolCallbackHandler)

    def process_request(self, request, client_address):
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address):
        wrapped = None
        try:
            request.settimeout(3)
            wrapped = self.tls_context.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
            wrapped.do_handshake()
            super().process_request_thread(wrapped, client_address)
        except OSError:
            (wrapped or request).close()
        finally:
            self._connections.release()

    def invoke(self, call, *, deadline, **metadata):
        if not self._invocations.acquire(blocking=False):
            raise ToolAccessError("tool_busy")
        try:
            future = self._executor.submit(self.tool_access.invoke, call, **metadata)
        except BaseException:
            self._invocations.release()
            raise
        future.add_done_callback(lambda _future: self._invocations.release())
        try:
            return future.result(timeout=max(0, deadline - time.monotonic()))
        except FutureTimeout:
            # Do not cancel, retry or imply that no Command was created. Native
            # receipt requires the platform result package, even after fetched.
            raise ToolAccessError("connector_read_failed") from None

    def server_close(self):
        super().server_close()
        self._executor.shutdown(wait=False, cancel_futures=True)


class ToolCallbackHandler(BaseHTTPRequestHandler):
    protocol_version, server_version = "HTTP/1.1", "AIOpsToolCallback"

    def setup(self):
        super().setup()
        self._deadline = time.monotonic() + GATEWAY_HANDLER_TIMEOUT_SECONDS
        self.connection.settimeout(max(0, self._deadline - time.monotonic()))
        self.rfile = _DeadlineReader(self.rfile, self.connection, self._deadline)

    def log_message(self, *_args):
        pass

    def do_POST(self):
        self._handle()

    def do_GET(self):
        self._respond(404, {"error": {"code": "not_found", "message": "Resource not found"}})

    do_PUT = do_DELETE = do_PATCH = do_GET

    def _handle(self):
        deadline = self._deadline
        request_id = None
        try:
            if self.path != TOOL_CALLBACK_PATH:
                self.do_GET()
                return
            lengths = self.headers.get_all("Content-Length", [])
            if (self.headers.get_all("Transfer-Encoding", []) or len(lengths) != 1
                    or not re.fullmatch(r"[0-9]{1,8}", lengths[0])
                    or not 0 < int(lengths[0]) <= MAX_TOOL_REQUEST_BYTES
                    or len(self.headers.get_all("Content-Type", [])) != 1
                    or self.headers.get_content_type() != "application/json"):
                raise ToolAccessError("invalid_request")
            for name in ("Key-Id", "Timestamp", "Nonce", "Runtime-Epoch", "Signature"):
                if len(self.headers.get_all("X-AIOps-" + name, [])) != 1:
                    raise ToolAccessError("unauthorized")
            body = self.rfile.read(int(lengths[0]))
            if len(body) != int(lengths[0]):
                raise ToolAccessError("invalid_request")
            epoch = self.headers["X-AIOps-Runtime-Epoch"]
            # Signature identity is transport only; ToolAccess independently
            # checks this declaration against grant and fresh Runtime health.
            role = self.server.verifier.verify("POST", self.path, self.headers, body, runtime_epoch=epoch)
            if role != "dsh_tool_callback":
                raise ToolAccessError("forbidden_service_role")
            call = validate("DshToolCallRequest", json.loads(body, object_pairs_hook=_unique, parse_constant=_nonfinite))
            request_id = call["request_id"]
            value = validate("DshToolCallResult", self.server.invoke(call, deadline=deadline,
                transport_key_id=self.headers["X-AIOps-Key-Id"], transport_epoch=epoch, http_request_id=uuid.uuid4().hex))
            self._respond(200 if value["status"] == "fetched" else 202, value)
        except TimeoutError:
            self.close_connection = True
        except SignatureError as exc:
            self._error({"runtime_busy": "tool_busy", "stale_cursor": "stale_epoch"}.get(exc.code, exc.code), request_id)
        except ToolAccessError as exc:
            self._error(exc.code, request_id, gap=exc.gap)
        except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
            self._error("invalid_request", request_id)
        except Exception:
            self._error("audit_unavailable", request_id)

    def _error(self, code, request_id, *, gap=None):
        status, message = ERRORS[code]
        value = {"error": {"code": code, "message": message, **({"gap": gap} if gap else {})},
                 **({"request_id": request_id} if request_id else {})}
        self._respond(status, validate("DshToolCallResult", value))

    def _respond(self, status, value):
        body = canonical_json(value)
        self.send_response(status)
        for name, value in (("Content-Type", "application/json"), ("Content-Length", str(len(body))),
                            ("Cache-Control", "no-store"), ("Connection", "close")):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON field")
        value[key] = item
    return value


def _nonfinite(_value):
    raise ValueError("Nonfinite JSON")


def enabled(environ):
    return environ.get("AIOPS_DSH_TOOL_PROXY_ENABLED", "false").lower() == "true"


def start_tool_callback(environ, tool_access_factory):
    if not enabled(environ):
        return None
    entries = json.loads(environ["AIOPS_DSH_TOOL_CALLBACK_KEYS"])
    keys = {key: load_pem_public_key(value["public_key"].encode()) for key, value in entries.items()}
    verifier = RequestVerifier(keys, permitted_roles={"dsh_tool_callback"},
        roles={key: value["role"] for key, value in entries.items()})
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(environ["AIOPS_GATEWAY_TOOL_CALLBACK_TLS_CERT"], environ["AIOPS_GATEWAY_TOOL_CALLBACK_TLS_KEY"])
    server = ToolCallbackHTTPServer(("0.0.0.0", int(environ.get("AIOPS_GATEWAY_TOOL_CALLBACK_PORT", "8443"))),
                                   tool_access_factory(), verifier, tls_context=tls)
    threading.Thread(target=server.serve_forever, name="gateway-tool-callback", daemon=True).start()
    return server
