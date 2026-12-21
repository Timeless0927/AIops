"""Pinned, signed HTTPS callback to Gateway; one request and no retry."""
from .lifecycle_operations import LifecycleOperations
import base64
import json
import ssl
from urllib import error, request
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.contracts.dsh import canonical_json, signature_payload, validate
from aiops.contracts.dsh_tool_proxy import CALLBACK_TIMEOUT_SECONDS, ERRORS, TOOL_CALLBACK_PATH, TOOL_ERROR_GAPS


class ToolCallbackError(ValueError):
    def __init__(self, code, *, gap=None):
        self.code = code
        self.gap = gap if gap in TOOL_ERROR_GAPS else None
        super().__init__(ERRORS[code][1])


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GatewayToolCallback:
    def __init__(self, base_url, key_id, signing_key, *, ca_file, clock, nonce,
                 timeout=CALLBACK_TIMEOUT_SECONDS, opener=None, operations=None):
        self.operations = operations or LifecycleOperations()
        parsed = urlsplit(base_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment or not ca_file
                or not isinstance(key_id, str) or not 1 <= len(key_id) <= 200
                or not isinstance(signing_key, Ed25519PrivateKey) or not 0 < timeout <= CALLBACK_TIMEOUT_SECONDS):
            raise ValueError("Invalid Gateway tool callback configuration")
        self._url, self._key_id, self._key = base_url.rstrip("/") + TOOL_CALLBACK_PATH, key_id, signing_key
        self._clock, self._nonce, self._timeout = clock, nonce, timeout
        self._opener = opener or request.build_opener(request.ProxyHandler({}), _NoRedirect(),
            request.HTTPSHandler(context=ssl.create_default_context(cafile=ca_file)))

    def call(self, admission, *, runtime_epoch):
        with self.operations.scope(self.operations.deadline(self._timeout)):
            return self.operations.call(object(), "gateway-request", lambda: self._call(admission, runtime_epoch=runtime_epoch))

    def _call(self, admission, *, runtime_epoch):
        call = validate("DshToolCallRequest", admission.call)
        body = canonical_json(call)
        timestamp, nonce = str(int(self._clock())), self._nonce()
        signature = self._key.sign(signature_payload("POST", TOOL_CALLBACK_PATH, timestamp, nonce, runtime_epoch, body))
        outbound = request.Request(self._url, data=body, method="POST", headers={
            "Content-Type": "application/json", "Accept": "application/json", "X-AIOps-Key-Id": self._key_id,
            "X-AIOps-Timestamp": timestamp, "X-AIOps-Nonce": nonce, "X-AIOps-Runtime-Epoch": runtime_epoch,
            "X-AIOps-Signature": base64.urlsafe_b64encode(signature).rstrip(b"=").decode(),
        })
        try:
            try:
                self.operations.check()
                response = self._opener.open(outbound, timeout=self._timeout)
            except error.HTTPError as exc:
                response = exc
            with response:
                status = response.status
                if response.headers.get_content_type() != "application/json":
                    raise ValueError("Invalid callback content type")
                raw = response.read(64 * 1024 + 1)
                if len(raw) > 64 * 1024:
                    raise ValueError("Oversized callback response")
                value = validate("DshToolCallResult", json.loads(raw, object_pairs_hook=_unique,
                    parse_constant=lambda _value: (_ for _ in ()).throw(ValueError("Nonfinite JSON"))))
                if "error" in value:
                    code = value["error"]["code"]
                    if status != ERRORS[code][0] or value.get("request_id", call["request_id"]) != call["request_id"]:
                        raise ValueError("Invalid callback error association")
                    raise ToolCallbackError(code, gap=value["error"].get("gap"))
                if (status != (200 if value["status"] == "fetched" else 202)
                        or value["request_id"] != call["request_id"] or value["tool_call_id"] != call["tool_call_id"]):
                    raise ValueError("Invalid callback association")
                return value
        except ToolCallbackError:
            raise
        except (OSError, error.URLError, TimeoutError, ValueError, TypeError, RecursionError):
            raise ToolCallbackError("connector_read_failed") from None


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON field")
        value[key] = item
    return value
