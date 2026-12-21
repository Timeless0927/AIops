"""Real TLS listener, verifier and isolated ToolAccess/Command owners."""
import http.client
import json
import socket
import ssl
import threading
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from aiops.contracts.dsh import canonical_json
from aiops.security.request_signature import RequestVerifier
from apps.aiops_k8s_gateway.tool_callback_http import ToolCallbackHTTPServer, start_tool_callback
from test_dsh_runtime_http import signed
from test_dsh_runtime_https_native import certificates
from tool_access_fixtures import tool_state, query_count


@pytest.fixture
def endpoint(tmp_path):
    fixture = tool_state(tmp_path)
    certificate, private = certificates(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certificate, private)
    key, other = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    fixture.callback_key, fixture.callback_ca = key, str(certificate)
    verifier = RequestVerifier({"callback": key.public_key(), "gateway": other.public_key()},
        roles={"callback": "dsh_tool_callback", "gateway": "gateway"}, permitted_roles={"gateway", "dsh_tool_callback"})
    server = ToolCallbackHTTPServer(("0.0.0.0", 0), fixture.core, verifier, tls_context=context)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client_context = ssl.create_default_context(cafile=str(certificate))
    def request(call=None, *, method="POST", path="/internal/v1/dsh-tools/calls", raw=None, headers=None,
                role="callback", nonce=None, timestamp=None):
        body = raw if raw is not None else canonical_json(call or fixture.call())
        auth = signed(key if role == "callback" else other, method, path, body,
            epoch="runtime-1", nonce=nonce, timestamp=timestamp)
        auth["X-AIOps-Key-Id"] = role
        values = {"Content-Type": "application/json", "Content-Length": str(len(body)), **auth, **(headers or {})}
        conn = http.client.HTTPSConnection("127.0.0.1", server.server_port, context=client_context, timeout=2)
        try:
            conn.putrequest(method, path)
            for name, value in values.items():
                if value is not None:
                    for item in value if isinstance(value, list) else [value]: conn.putheader(name, item)
            conn.endheaders(body)
            response = conn.getresponse()
            assert response.getheader("Cache-Control") == "no-store"
            return response.status, json.load(response)
        finally:
            conn.close()
    try:
        yield fixture, request, server, client_context
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_http_signed_tls_fetch_and_nonce_replay(endpoint):
    fixture, request, _, _ = endpoint
    call = fixture.call()
    status, result = request(call, nonce="A" * 32)
    assert status == 200 and result["status"] == "fetched"
    assert request(call, nonce="A" * 32)[1]["error"]["code"] == "nonce_replayed"
    assert query_count(fixture) == 1


@pytest.mark.parametrize("headers,code", [
    ({"Content-Length": None}, "invalid_request"), ({"Content-Length": ["1", "1"]}, "invalid_request"),
    ({"Content-Length": "16385"}, "invalid_request"), ({"Transfer-Encoding": "chunked"}, "invalid_request"),
    ({"Content-Type": "text/plain"}, "invalid_request"), ({"X-AIOps-Signature": None}, "unauthorized"),
    ({"X-AIOps-Nonce": ["A" * 32, "B" * 32]}, "unauthorized"),
])
def test_http_invalid_headers_never_invoke_adapter(endpoint, headers, code):
    fixture, request, _, _ = endpoint
    assert request(headers=headers)[1]["error"]["code"] == code
    assert query_count(fixture) == 0


@pytest.mark.parametrize("raw", [b'{"request_id":"a","request_id":"b"}', b'{"value":NaN}', b'[]'])
def test_http_strict_json_never_invoke_adapter(endpoint, raw):
    fixture, request, _, _ = endpoint
    assert request(raw=raw)[1]["error"]["code"] == "invalid_request"
    assert query_count(fixture) == 0


@pytest.mark.parametrize("method,path", [("GET", "/internal/v1/dsh-tools/calls"),
    ("POST", "/internal/v1/dsh-tools/calls?target=other"), ("POST", "/api/v1/tools"), ("GET", "/internal/v1/health")])
def test_http_listener_only_exposes_exact_callback_route(endpoint, method, path):
    fixture, request, _, _ = endpoint
    assert request(method=method, path=path)[0] == 404 and query_count(fixture) == 0


def test_http_gateway_role_and_expired_signature_cannot_read(endpoint):
    fixture, request, _, _ = endpoint
    assert request(role="gateway")[1]["error"]["code"] == "forbidden_service_role"
    assert request(timestamp="1")[1]["error"]["code"] == "unauthorized"
    assert query_count(fixture) == 0


def test_http_tls_is_required_and_idle_handshake_does_not_block_callback(endpoint):
    fixture, request, server, _ = endpoint
    idle = socket.create_connection(("127.0.0.1", server.server_port), timeout=1)
    try:
        assert request()[0] == 200
        assert query_count(fixture) == 1
    finally:
        idle.close()
    with pytest.raises(ValueError, match="TLS"):
        ToolCallbackHTTPServer(("0.0.0.0", 0), fixture.core, server.verifier, tls_context=None)


def test_http_connection_capacity_rejects_ninth_peer(endpoint):
    _, _, server, context = endpoint
    peers = []
    try:
        for _ in range(8):
            connection = context.wrap_socket(socket.create_connection(("127.0.0.1", server.server_port), timeout=1),
                                             server_hostname="127.0.0.1")
            peers.append(connection)
        with pytest.raises((OSError, ssl.SSLError)):
            context.wrap_socket(socket.create_connection(("127.0.0.1", server.server_port), timeout=1),
                                server_hostname="127.0.0.1")
    finally:
        for peer in peers: peer.close()


def test_http_default_disabled_does_not_read_config_or_build_owner():
    assert start_tool_callback({}, lambda: pytest.fail("disabled listener built owner")) is None


def test_http_actual_runtime_callback_verifies_gateway_tls_and_receipt(endpoint):
    import time
    import secrets
    from apps.aiops_dsh_runtime.gateway_tool_callback import GatewayToolCallback
    from apps.aiops_dsh_runtime.tool_gate import Admission
    fixture, _, server, _ = endpoint
    callback = GatewayToolCallback("https://127.0.0.1:" + str(server.server_port), "callback", fixture.callback_key,
        ca_file=fixture.callback_ca, clock=time.time, nonce=lambda: secrets.token_hex(16))
    result = callback.call(Admission("a" * 32, fixture.call()), runtime_epoch="runtime-1")
    assert result["status"] == "fetched" and query_count(fixture) == 1


@pytest.mark.parametrize("phase", ["header", "body"])
def test_http_slow_bytes_cannot_extend_absolute_request_deadline(endpoint, monkeypatch, phase):
    from apps.aiops_k8s_gateway import tool_callback_http
    monkeypatch.setattr(tool_callback_http, "GATEWAY_HANDLER_TIMEOUT_SECONDS", 0.3)
    fixture, _, server, context = endpoint
    peer = context.wrap_socket(socket.create_connection(("127.0.0.1", server.server_port), timeout=1),
                               server_hostname="127.0.0.1")
    peer.settimeout(1)
    path = "/internal/v1/dsh-tools/calls"
    prefix = f"POST {path} HTTP/1.1\r\nHost: localhost\r\n"
    if phase == "header":
        prefix += "X-Slow: "
    else:
        headers = signed(fixture.callback_key, "POST", path, b"", epoch="runtime-1")
        headers["X-AIOps-Key-Id"] = "callback"
        prefix += "Content-Type: application/json\r\nContent-Length: 16384\r\n"
        prefix += "".join(f"{name}: {value}\r\n" for name, value in headers.items()) + "\r\n"
    stop = threading.Event()
    def drip():
        while not stop.wait(0.03):
            try:
                peer.sendall(b"x")
            except OSError:
                return
    sender = threading.Thread(target=drip, daemon=True)
    started = time.monotonic()
    try:
        peer.sendall(prefix.encode())
        sender.start()
        assert peer.recv(4096) == b""
        assert time.monotonic() - started < 0.8
        assert query_count(fixture) == 0
    finally:
        stop.set()
        sender.join(1)
        peer.close()
