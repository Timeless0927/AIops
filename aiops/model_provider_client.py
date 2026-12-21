"""Signed HTTPS client for the single Model Provider owner.

Used by Gateway administration.
There is no local database or environment-model fallback. Only two safe management
reads can rediscover a rotated epoch once; mutations are never replayed.
"""
from __future__ import annotations

import base64
import json
import secrets
import ssl
import time
from pathlib import Path
from urllib import error, request
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.contracts.dsh import canonical_json, signature_payload, validate
from aiops.contracts.dsh_model_provider import ModelProviderError


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *_args):
        return None


class ModelProviderClient:
    """Transport uses its own service signing identity, never user credentials."""

    def __init__(self, base_url, key_id, signing_key, *, ca_file=None, timeout=10,
                 clock=time.time, nonce=lambda: secrets.token_hex(16), opener=None):
        parsed = urlsplit(base_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
                or not isinstance(key_id, str) or not 0 < len(key_id) <= 200
                or not isinstance(signing_key, Ed25519PrivateKey)):
            raise ModelProviderError("owner_unavailable", "Model Provider transport is not configured")
        self._base, self._key_id, self._key = base_url.rstrip("/"), key_id, signing_key
        self._timeout, self._clock, self._nonce = timeout, clock, nonce
        self._opener = opener or request.build_opener(request.ProxyHandler({}), _NoRedirect(),
            request.HTTPSHandler(context=ssl.create_default_context(cafile=ca_file)))

    @classmethod
    def from_config(cls, *, base_url, key_id, private_key_path, ca_file=None):
        try:
            key = serialization.load_pem_private_key(Path(private_key_path).read_bytes(), password=None)
            return cls(base_url, key_id, key, ca_file=ca_file)
        except (OSError, ValueError, TypeError) as exc:
            raise ModelProviderError("owner_unavailable", "Model Provider transport is not configured") from exc

    def call(self, method, path, payload=None):
        """Return status/body, including owner errors; never replay a mutation."""
        try:
            for attempt in range(2):
                status, health = self._send("GET", "/internal/v1/health", None, None)
                if status not in {200, 503}:
                    raise ValueError("Invalid health status")
                validate("DshRuntimeHealth", health)
                status, response = self._send(method, path, payload, health["runtime_epoch"])
                owner_error = response.get("error")
                if not (attempt == 0 and method == "GET" and payload is None
                        and path in {"/internal/v1/model-provider", "/internal/v1/model-provider/status"}
                        and status == 409 and isinstance(owner_error, dict)
                        and owner_error.get("code") == "stale_cursor"):
                    return status, response
        except (OSError, ValueError, TypeError, RecursionError):
            return 503, {"error": {"code": "owner_unavailable", "message": "Model Provider owner is unavailable"}}


    def _send(self, method, path, payload, epoch):
        body = canonical_json(payload) if payload is not None else b""
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if epoch is not None:
            timestamp, nonce = str(int(self._clock())), self._nonce()
            signature = self._key.sign(signature_payload(method, path, timestamp, nonce, epoch, body))
            headers.update({"X-AIOps-Key-Id": self._key_id, "X-AIOps-Timestamp": timestamp,
                "X-AIOps-Nonce": nonce, "X-AIOps-Runtime-Epoch": epoch,
                "X-AIOps-Signature": base64.urlsafe_b64encode(signature).rstrip(b"=").decode()})
        outbound = request.Request(self._base + path, data=body if payload is not None else None,
                                   headers=headers, method=method)
        try:
            response = self._opener.open(outbound, timeout=self._timeout)
        except error.HTTPError as exc:
            response = exc
        with response:
            raw = response.read(64 * 1024 + 1)
            if len(raw) > 64 * 1024:
                raise ValueError("Oversized Model Provider response")
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError("Invalid Model Provider response")
            return response.status, value
