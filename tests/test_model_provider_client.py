"""Bounded management reads through the public signed-client transport seam."""
from __future__ import annotations

import base64
import io
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.contracts.dsh import canonical_json, signature_payload
from aiops.model_provider_client import ModelProviderClient


ROOT = "/internal/v1/model-provider"
HEALTH = "/internal/v1/health"
SAFE_READS = (ROOT, ROOT + "/status")
OLD_EPOCH, NEW_EPOCH = "a" * 32, "b" * 32


class Response(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(canonical_json(body))
        self.status = status


class Owner:
    """Record actual urllib Requests; never open a socket or inherit credentials."""
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []
        self.timeouts = []

    def open(self, outbound, *, timeout):
        self.requests.append(outbound)
        self.timeouts.append(timeout)
        assert self.replies, "Unexpected additional owner request"
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, body = reply
        if status >= 400:
            raise HTTPError(outbound.full_url, status, "fixture owner response", {},
                            io.BytesIO(canonical_json(body)))
        return Response(status, body)


def health(epoch, status=503):
    return status, {"tool_proxy": "disabled", "ready": status == 200, "runtime_epoch": epoch, "profile_digest": "f" * 64}


def stale(marker="first"):
    return 409, {"error": {"code": "stale_cursor", "message": "Runtime epoch changed"}, "marker": marker}


def client(replies, *, key_id="gateway-fixture"):
    owner = Owner(replies)
    # Synthetic test identity, unrelated to any deployed service credential.
    key = Ed25519PrivateKey.from_private_bytes(b"g" * 32)
    nonces = iter(f"{value:032x}" for value in range(1, 4))
    value = ModelProviderClient("https://owner.example.test", key_id, key,
        clock=lambda: 1_700_000_000, nonce=lambda: next(nonces), opener=owner)
    return value, owner, key


def assert_health(outbound):
    assert outbound.full_url == "https://owner.example.test" + HEALTH
    assert outbound.get_method() == "GET" and outbound.data is None
    headers = {name.lower(): value for name, value in outbound.header_items()}
    assert set(headers) == {"accept", "content-type"}


def assert_signed(outbound, key, *, method, path, payload, epoch, number, key_id):
    assert outbound.full_url == "https://owner.example.test" + path
    assert outbound.get_method() == method
    assert outbound.data == (canonical_json(payload) if payload is not None else None)
    headers = {name.lower(): value for name, value in outbound.header_items()}
    assert set(headers) == {"accept", "content-type", "x-aiops-key-id", "x-aiops-timestamp",
                            "x-aiops-nonce", "x-aiops-runtime-epoch", "x-aiops-signature"}
    assert headers["x-aiops-key-id"] == key_id
    assert headers["x-aiops-timestamp"] == "1700000000"
    assert headers["x-aiops-runtime-epoch"] == epoch
    assert headers["x-aiops-nonce"] == f"{number:032x}"
    assert len(base64.urlsafe_b64decode(headers["x-aiops-nonce"])) >= 16
    signature = headers["x-aiops-signature"]
    raw_path = urlsplit(outbound.full_url).path
    if urlsplit(outbound.full_url).query:
        raw_path += "?" + urlsplit(outbound.full_url).query
    key.public_key().verify(base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)),
        signature_payload(method, raw_path, headers["x-aiops-timestamp"], headers["x-aiops-nonce"],
                          epoch, outbound.data or b""))


def assert_exchanges(owner, key, *, path, epochs, method="GET", payload=None, key_id="gateway-fixture"):
    assert len(owner.requests) == 2 * len(epochs)
    assert owner.timeouts == [10] * len(owner.requests)
    assert not owner.replies
    for number, epoch in enumerate(epochs, 1):
        assert_health(owner.requests[2 * (number - 1)])
        assert_signed(owner.requests[2 * number - 1], key, method=method, path=path,
                      payload=payload, epoch=epoch, number=number, key_id=key_id)
    if len(epochs) == 2:
        assert owner.requests[1] is not owner.requests[3]


@pytest.mark.parametrize("path", SAFE_READS)
@pytest.mark.parametrize("initial_health_status", (200, 503))
def test_management_epoch_conflict_rediscovers_once_with_same_identity_and_fresh_nonce(path, initial_health_status):
    field = "model_provider" if path == ROOT else "model"
    result = {field: {"readiness": "not_ready", "runtime": {"active_model_revision": None}}}
    value, owner, key = client([health(OLD_EPOCH, initial_health_status), stale(),
                                health(NEW_EPOCH), (200, result)])
    assert value.call("GET", path) == (200, result)
    assert_exchanges(owner, key, path=path, epochs=(OLD_EPOCH, NEW_EPOCH))


@pytest.mark.parametrize("path", SAFE_READS)
@pytest.mark.parametrize("status,code", ((409, "stale_cursor"), (403, "forbidden_service_role"),
                                        (503, "owner_unavailable")))
def test_second_read_response_is_returned_without_a_third_attempt(path, status, code):
    final = {"error": {"code": code, "message": "second response"}, "marker": "final"}
    value, owner, key = client([health(OLD_EPOCH), stale(), health(NEW_EPOCH), (status, final)])
    assert value.call("GET", path) == (status, final)
    assert_exchanges(owner, key, path=path, epochs=(OLD_EPOCH, NEW_EPOCH))


@pytest.mark.parametrize("status,code", ((200, None), (400, "invalid_request"), (401, "unauthorized"),
    (403, "forbidden_service_role"), (409, "nonce_replayed"), (409, "model_revision_mismatch"),
    (429, "runtime_busy"), (503, "owner_unavailable")))
def test_other_owner_responses_are_preserved_without_rediscovery(status, code):
    result = {"error": {"code": code}, "marker": "original"}
    value, owner, key = client([health(OLD_EPOCH), (status, result)])
    assert value.call("GET", ROOT) == (status, result)
    assert_exchanges(owner, key, path=ROOT, epochs=(OLD_EPOCH,))


@pytest.mark.parametrize("error_value", (None, "stale_cursor", []))
def test_nonobject_error_is_not_mistaken_for_an_epoch_conflict(error_value):
    result = {"error": error_value}
    value, owner, key = client([health(OLD_EPOCH), (409, result)])
    assert value.call("GET", ROOT) == (409, result)
    assert_exchanges(owner, key, path=ROOT, epochs=(OLD_EPOCH,))


@pytest.mark.parametrize("method,path,payload,key_id", (
    ("PUT", ROOT, {"operation_id": "save-once"}, "gateway-fixture"),
    ("DELETE", ROOT, {"operation_id": "delete-once"}, "gateway-fixture"),
    ("POST", ROOT + "/test", {"operation_id": "probe-once"}, "gateway-fixture"),
    ("POST", "/internal/v1/sessions/frozen/inputs", {"operation_id": "input-once"}, "gateway-fixture"),
    ("GET", "/internal/v1/sessions/frozen/history", None, "gateway-fixture"),
    ("GET", ROOT + "/status?unexpected=1", None, "gateway-fixture"),
    ("GET", ROOT + "/status/", None, "gateway-fixture"),
    ("GET", ROOT + "/test", None, "gateway-fixture"),
    ("GET", ROOT, {"unexpected": "body"}, "gateway-fixture"),
))
def test_mutation_input_and_nonexact_reads_never_replay(method, path, payload, key_id):
    original = stale()
    value, owner, key = client([health(OLD_EPOCH), original], key_id=key_id)
    assert value.call(method, path, payload) == original
    assert_exchanges(owner, key, path=path, epochs=(OLD_EPOCH,), method=method,
                     payload=payload, key_id=key_id)


@pytest.mark.parametrize("rediscovery", ((401, {"error": {"code": "unauthorized"}}),
    (503, {"tool_proxy": "disabled", "ready": False}), OSError("fixture transport unavailable")))
def test_failed_rediscovery_does_not_send_another_signed_request(rediscovery):
    value, owner, key = client([health(OLD_EPOCH), stale(), rediscovery])
    status, body = value.call("GET", ROOT)
    assert status == 503 and body["error"]["code"] == "owner_unavailable"
    assert len(owner.requests) == 3 and owner.timeouts == [10, 10, 10]
    assert not owner.replies
    assert_health(owner.requests[0])
    assert_signed(owner.requests[1], key, method="GET", path=ROOT, payload=None,
                  epoch=OLD_EPOCH, number=1, key_id="gateway-fixture")
    assert_health(owner.requests[2])
