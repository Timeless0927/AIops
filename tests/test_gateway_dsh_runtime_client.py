"""Real signing/client serialization with a controlled HTTPS transport seam."""

import base64
import io
import json
import socket
from http.client import HTTPResponse
from types import SimpleNamespace
from urllib import error
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

from aiops.contracts.dsh import DshContractError, canonical_json, encode_cursor, signature_payload
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeClient, DshRuntimeError


class Response(io.BytesIO):
    status = 200


class Opener:
    def __init__(self, value):
        self.value, self.calls = value, []

    def open(self, request, *, timeout):
        self.calls.append(request)
        if isinstance(self.value, Exception):
            raise self.value
        return Response(canonical_json(self.value))


@pytest.mark.parametrize('status', [200, 400, 503])
def test_b1_headers_exhaust_deadline_before_any_body_read(status):
    ticks, reads, opens = [11.0], [], []
    class Body(Response):
        def read(self, size=-1):
            reads.append(ticks[0])
            ticks[0] += 0.5
            return super().read(size)
    class Headers:
        def open(self, request, *, timeout):
            opens.append(timeout)
            ticks[0] = 12
            body = Body(b'{}')
            if status != 200:
                raise error.HTTPError(request.full_url, status, 'offline', {}, body)
            return body
    client = DshRuntimeClient('https://runtime.test', 'offline',
        Ed25519PrivateKey.from_private_bytes(bytes(range(32))), opener=Headers())
    with pytest.raises(DshRuntimeError):
        client.health(require_ready=False, deadline=12, monotonic=lambda: ticks[0])
    assert opens == [1] and reads == [] and ticks[0] == 12


@pytest.mark.parametrize('status', [200, 400, 503])
@pytest.mark.parametrize('exhaust_body', [False, True])
def test_b1_each_blocking_body_chunk_consumes_the_same_deadline(status, exhaust_body):
    ticks, timeouts, reads, opens = [10.0], [], [], []
    value = ({'error': {'code': 'runtime_unavailable', 'message': 'offline'}} if status == 400 else
             {'ready': status == 200, 'tool_proxy': 'alive', 'runtime_epoch': 'epoch', 'profile_digest': 'a'*64})
    raw = canonical_json(value)
    class Body(HTTPResponse):
        # Controlled body/socket Adapter; no socket is created or connected.
        status = 200
        def __init__(self):
            def readinto(buffer):
                reads.append(ticks[0])
                ticks[0] = 12 if exhaust_body else ticks[0]+0.25
            self.fp = SimpleNamespace(raw=SimpleNamespace(
                _sock=SimpleNamespace(settimeout=timeouts.append), readinto=readinto))
            self.parts = [raw[:len(raw)//2], raw[len(raw)//2:]]
        def __enter__(self): return self
        def __exit__(self, *args): self.close()
        def close(self): self.fp = None
        def read(self, size=-1):
            reads.append(ticks[0])
            ticks[0] += 0.5
            self.close()
            return raw
        def read1(self, size=-1):
            self.fp.raw.readinto(None)
            part = self.parts.pop(0)
            if not self.parts: self.close()
            return part
    class Headers:
        def open(self, request, *, timeout):
            opens.append(timeout)
            ticks[0] = 10.5
            if status != 200:
                raise error.HTTPError(request.full_url, status, 'offline', {}, Body())
            return Body()
    client = DshRuntimeClient('https://runtime.test', 'offline',
        Ed25519PrivateKey.from_private_bytes(bytes(range(32))), opener=Headers())
    if exhaust_body or status == 400:
        with pytest.raises(DshRuntimeError) as rejected:
            client.health(require_ready=False, deadline=12, monotonic=lambda: ticks[0])
        assert rejected.value.code == 'runtime_unavailable'
    else:
        assert client.health(require_ready=False, deadline=12, monotonic=lambda: ticks[0]) == value
    assert opens == [2]
    assert timeouts == ([1.5] if exhaust_body else [1.5, 1.25])
    assert reads == ([10.5] if exhaust_body else [10.5, 10.75])


@pytest.mark.parametrize('status', [200, 400, 503])
@pytest.mark.parametrize('exhaust_at', [None, 'size', 'trailer'])
def test_b1_stdlib_chunk_headers_and_trailers_share_raw_read_deadline(status, exhaust_at):
    ticks, starts, timeouts = [10.0], [], []
    value = ({'error': {'code': 'runtime_unavailable', 'message': 'offline'}} if status == 400 else
             {'ready': status == 200, 'tool_proxy': 'alive', 'runtime_epoch': 'epoch', 'profile_digest': 'a'*64})
    payload = canonical_json(value)
    class OfflineSocket:
        # Real stdlib HTTPResponse/BufferedReader/SocketIO; no native socket.
        def __init__(self):
            self.parts = [(None, f'HTTP/1.1 {status} Offline\r\nTransfer-Encoding: chunked\r\n\r\n'.encode()),
                ('size', f'{len(payload):x}\r'.encode()), ('size', b'\n'), ('data', payload),
                ('data', b'\r\n'), ('size', b'0\r\n'), ('trailer', b'X-Offline: a\r'),
                ('trailer', b'\n'), ('trailer', b'\r\n')]
        def makefile(self, mode): return io.BufferedReader(socket.SocketIO(self, mode))
        def settimeout(self, timeout): timeouts.append(timeout)
        def _decref_socketios(self): pass
        def recv_into(self, target):
            phase, part = self.parts.pop(0)
            assert len(part) <= len(target)
            target[:len(part)] = part
            if phase is not None:
                starts.append(ticks[0])
                ticks[0] = 12 if phase == exhaust_at else ticks[0] + 0.1
            return len(part)
    class Headers:
        def open(self, request, *, timeout):
            assert timeout == 2
            body = HTTPResponse(OfflineSocket())
            body.begin()
            ticks[0] = 10.5
            if status != 200:
                raise error.HTTPError(request.full_url, status, 'offline', {}, body)
            return body
    client = DshRuntimeClient('https://runtime.test', 'offline',
        Ed25519PrivateKey.from_private_bytes(bytes(range(32))), opener=Headers())
    if exhaust_at or status == 400:
        with pytest.raises(DshRuntimeError) as rejected:
            client.health(require_ready=False, deadline=12, monotonic=lambda: ticks[0])
        assert rejected.value.code == 'runtime_unavailable'
    else:
        assert client.health(require_ready=False, deadline=12, monotonic=lambda: ticks[0]) == value
    assert timeouts == pytest.approx([12-start for start in starts])
    assert starts and all(start < 12 for start in starts)
    if exhaust_at:
        assert ticks[0] == 12


@pytest.mark.parametrize("exhaust_at", [None, "key", "tls", "opener", "read"])
def test_health_config_uses_one_deadline_after_key_tls_and_before_open(tmp_path, monkeypatch, exhaust_at):
    from apps.aiops_k8s_gateway import dsh_runtime_client as module
    ticks, timeouts = [0.0], []
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))  # Offline test vector only.
    key_file = tmp_path / "synthetic-key.pem"
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    health = {"tool_proxy": "alive", "ready": True, "runtime_epoch": "epoch", "profile_digest": "a" * 64}
    def spend(stage):
        ticks[0] += 2 if exhaust_at == stage else 0.25
    original_read = Path.read_bytes
    def read_key(path):
        raw = original_read(path)
        spend("key")
        return raw
    def tls(**kwargs):
        spend("tls")
        return object()
    class HealthResponse(Response):
        def read(self, *args):
            if exhaust_at == "read":
                ticks[0] = 2
            return super().read(*args)
    class HealthOpener:
        def open(self, request, *, timeout):
            timeouts.append(timeout)
            assert timeout <= 1 - ticks[0]
            return HealthResponse(canonical_json(health))
    def opener(*args):
        spend("opener")
        return HealthOpener()
    monkeypatch.setattr(Path, "read_bytes", read_key)
    monkeypatch.setattr(module.ssl, "create_default_context", tls)
    monkeypatch.setattr(module.request, "build_opener", opener)
    def run():
        client = DshRuntimeClient.from_config(base_url="https://runtime.test", key_id="offline",
            private_key_path=str(key_file), timeout=2, deadline=1, monotonic=lambda: ticks[0])
        return client.health(deadline=1, monotonic=lambda: ticks[0])
    if exhaust_at is None:
        assert run() == health
        assert timeouts == [0.25]
    else:
        with pytest.raises(DshRuntimeError) as rejected:
            run()
        assert rejected.value.code == "runtime_unavailable"
        assert timeouts == ([0.25] if exhaust_at == "read" else [])


def test_expired_health_deadline_does_not_open_or_read_config(tmp_path):
    with pytest.raises(DshRuntimeError) as rejected:
        DshRuntimeClient.from_config(base_url="https://runtime.test", key_id="offline",
            private_key_path=str(tmp_path / "absent.pem"), deadline=1, monotonic=lambda: 1)
    assert "deadline" in str(rejected.value)


def test_history_signs_exact_path_query_and_never_sends_user_credentials():
    key = Ed25519PrivateKey.generate()
    opener = Opener({"native_id": "native-1", "events": [], "next_cursor": None, "has_more": False})
    client = DshRuntimeClient("https://runtime.test", "gateway-key", key, opener=opener, clock=lambda: 123,
                              nonce=lambda: "0" * 32)
    cursor = encode_cursor("native-1", "epoch", 2)
    client.history("native-1", runtime_epoch="epoch", after=cursor, limit=20)
    request = opener.calls[0]
    signature = request.get_header("X-aiops-signature")
    key.public_key().verify(base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)),
                            signature_payload("GET", request.selector, "123", "0" * 32, "epoch", b""))
    assert request.data is None
    assert not any(header.lower() in {"cookie", "authorization", "x-user-id"} for header in request.headers)
    assert "/history?" in request.selector and "limit=20" in request.selector


@pytest.mark.parametrize("url", ["http://runtime.test", "https://user:secret@runtime.test", "https://runtime.test?redirect=1"])
def test_configuration_requires_pinned_https_origin(url):
    with pytest.raises(DshRuntimeError):
        DshRuntimeClient(url, "key", Ed25519PrivateKey.generate())


def test_native_association_and_unknown_fields_are_rejected():
    opener = Opener({"native_id": "other", "events": [], "next_cursor": None, "has_more": False})
    client = DshRuntimeClient("https://runtime.test", "key", Ed25519PrivateKey.generate(), opener=opener)
    with pytest.raises(DshRuntimeError) as exc:
        client.history("native-1", runtime_epoch="epoch")
    assert exc.value.code == "invalid_runtime_response"
    opener.value = {"native_id": "native-1", "events": [], "next_cursor": None, "has_more": False, "cookie": "secret"}
    with pytest.raises(DshRuntimeError):
        client.history("native-1", runtime_epoch="epoch")


def test_get_transport_failure_does_not_execute_or_retry():
    opener = Opener(error.URLError("unreachable"))
    client = DshRuntimeClient("https://runtime.test", "key", Ed25519PrivateKey.generate(), opener=opener)
    with pytest.raises(DshRuntimeError) as exc:
        client.view("native-1", runtime_epoch="epoch")
    assert exc.value.code == "runtime_unavailable" and not exc.value.uncertain
    assert len(opener.calls) == 1 and opener.calls[0].method == "GET"


def test_nonready_health_still_discovers_epoch_for_passive_history_only():
    value = {"tool_proxy": "disabled", "ready": False, "runtime_epoch": "epoch", "profile_digest": "a" * 64}
    failure = error.HTTPError("https://runtime.test/internal/v1/health", 503, "Not ready", {}, io.BytesIO(canonical_json(value)))
    opener = Opener(failure)
    client = DshRuntimeClient("https://runtime.test", "key", Ed25519PrivateKey.generate(), opener=opener)
    assert client.health(require_ready=False) == value
    opener.value = error.HTTPError("https://runtime.test/internal/v1/health", 503, "Not ready", {}, io.BytesIO(canonical_json(value)))
    with pytest.raises(DshRuntimeError) as rejected:
        client.health()
    assert rejected.value.code == "runtime_unavailable"
    assert all(request.method == "GET" for request in opener.calls)


def test_disabled_submit_wire_identical_without_tool_grant():
    payload = {"capacity_class": "interactive", "operation_id": "op-1", "action": "start", "content": "分析", "facts": [],
               "expected_cursor": None, "runtime_epoch": "epoch", "profile_digest": "a" * 64,
               "model_revision": "model-1", "purpose": "chat", "attachments": []}
    receipt = {"native_id": "native-1", "operation_id": "op-1", "runtime_epoch": "epoch",
               "accepted": True, "model_revision": "model-1", "capacity_class": "interactive"}
    key = Ed25519PrivateKey.generate()
    opener = Opener(receipt)
    client = DshRuntimeClient("https://runtime.test", "key", key, opener=opener, clock=lambda: 123,
                              nonce=lambda: "0" * 32)
    golden = (b'{"action":"start","attachments":[],"capacity_class":"interactive","content":"\xe5\x88\x86\xe6\x9e\x90","expected_cursor":null,"facts":[],"model_revision":"model-1",'
              b'"operation_id":"op-1","profile_digest":"' + b"a" * 64 + b'","purpose":"chat","runtime_epoch":"epoch"}')
    client.submit("native-1", payload)
    client.submit("native-1", payload, tool_grant=None)
    assert all(request.data == golden for request in opener.calls)
    assert opener.calls[0].headers == opener.calls[1].headers
    grant = {"capability": "c" * 43, "expires_at": "2026-10-30T01:00:00Z",
             "tools": [{"name": "netdev_interfaces", "version": 1, "description": "Read interfaces",
                        "input_schema": {"type": "object", "additionalProperties": False, "properties": {}}}],
             "skills": [], "max_calls": 8, "max_result_bytes": 131072}
    client.submit("native-1", payload, tool_grant=grant)
    sent = opener.calls[-1]
    assert json.loads(sent.data) == {**payload, "tool_grant": grant} and "tool_grant" not in payload
    signature = sent.get_header("X-aiops-signature")
    key.public_key().verify(base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)),
                            signature_payload("POST", sent.selector, "123", "0" * 32, "epoch", sent.data))
    with pytest.raises(DshContractError):
        client.submit("native-1", {**payload, "tool_grant": grant})
    with pytest.raises(DshContractError):
        client.submit("native-1", payload, tool_grant={})
    assert len(opener.calls) == 3


def input_failure(status, code, *, change=None, response_url=None):
    value = {"purpose": "chat", "action": "start", "capacity_class": "interactive",
             "operation_id": "original-op", "model_revision": "original-revision",
             "runtime_epoch": "original-epoch", "profile_digest": "a" * 64,
             "expected_cursor": None, "content": "Controlled input", "facts": [], "attachments": []}
    payload = {"error": {"code": code, "message": "Controlled refusal"}, "operation_id": value["operation_id"],
               "admission": {"native_id": "native-1", "dispatch_state": "not_dispatched",
                   **{key: value[key] for key in ("operation_id", "capacity_class", "runtime_epoch",
                                                "model_revision", "profile_digest")}}}
    if change:
        change(payload)
    class Failure(Opener):
        def open(self, request, *, timeout):
            self.calls.append(request)
            raise error.HTTPError(response_url or request.full_url, status, "Controlled", {},
                                  io.BytesIO(canonical_json(payload)))
    opener = Failure(None)
    client = DshRuntimeClient("https://runtime.test", "key", Ed25519PrivateKey.generate(), opener=opener)
    with pytest.raises(DshRuntimeError) as failure:
        client.submit("native-1", value)
    assert len(opener.calls) == 1  # A refusal or unknown outcome never retries.
    return failure.value


@pytest.mark.parametrize("status,code", [(409, "stale_cursor"), (429, "runtime_busy")])
@pytest.mark.parametrize("field,bad", [
    ("missing", None), ("native_id", "other-native"), ("operation_id", "other-op"),
    ("capacity_class", "alert"), ("runtime_epoch", "current-read-epoch"),
    ("model_revision", "other-revision"), ("profile_digest", "b" * 64),
    ("dispatch_state", "attempting"), ("outer_operation_id", "other-op"), ("exact", None),
])
def test_input_4xx_requires_exact_rejection_proof(status, code, field, bad):
    def change(payload):
        if field == "missing":
            payload.pop("admission")
        elif field == "outer_operation_id":
            payload["operation_id"] = bad
        elif field != "exact":
            payload["admission"][field] = bad
    failure = input_failure(status, code, change=change)
    assert failure.uncertain is (field != "exact")
    if field == "missing":
        assert failure.code == code  # Preserve the error; it cannot prove non-execution.


@pytest.mark.parametrize("status,code", [
    (400, "profile_mismatch"), (413, "native_input_too_large"), (503, "runtime_unavailable"),
])
def test_other_input_errors_without_proof_are_uncertain(status, code):
    failure = input_failure(status, code, change=lambda payload: payload.pop("admission"))
    assert failure.code == code and failure.uncertain


@pytest.mark.parametrize("status,code,response_url", [
    (401, "runtime_unavailable", None), (403, "runtime_busy", None),
    (504, "dispatch_uncertain", None), (409, "unknown_code", None),
    (302, "runtime_busy", None), (200, "runtime_busy", None),
    (503, "runtime_unavailable", "https://other.test/internal/v1/sessions/native-1/inputs"),
    (503, "runtime_unavailable", "https://runtime.test/internal/v1/sessions/other-native/inputs"),
])
def test_exact_looking_proof_cannot_override_untrusted_or_uncertain_exit(status, code, response_url):
    assert input_failure(status, code, response_url=response_url).uncertain
