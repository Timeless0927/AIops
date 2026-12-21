"""Ed25519 verification and an epoch-local replay cache."""
from __future__ import annotations

import base64
import re
import threading
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from aiops.contracts.dsh import signature_payload


class SignatureError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class RequestVerifier:
    def __init__(self, public_keys: dict[str, Ed25519PublicKey], *, permitted_roles, roles=None, clock=time.time):
        if not public_keys or any(not isinstance(k, Ed25519PublicKey) for k in public_keys.values()):
            raise ValueError("Ed25519 verification keys are required")
        self._keys, self._clock = dict(public_keys), clock
        self._roles = dict(roles) if roles is not None else {key: "gateway" for key in public_keys}
        if set(self._roles) != set(self._keys) or set(self._roles.values()) - set(permitted_roles):
            raise ValueError("Each verification key requires an explicit permitted service role")
        self._nonces = {}
        self._lock = threading.Lock()

    def verify(self, method, raw_path, headers, body, *, runtime_epoch):
        fields = [headers.get("X-AIOps-" + name) for name in
                  ("Key-Id", "Timestamp", "Nonce", "Runtime-Epoch", "Signature")]
        key_id, timestamp, nonce, epoch, signature = fields
        try:
            if not all(isinstance(v, str) and 0 < len(v) <= 200 for v in fields):
                raise ValueError("metadata")
            if not re.fullmatch(r"[0-9]{1,12}", timestamp) or abs(self._clock() - int(timestamp)) > 30:
                raise ValueError("timestamp")
            if len(_decode(nonce)) < 16 or len(_decode(signature)) != 64:
                raise ValueError("encoding")
            key = self._keys[key_id]
            key.verify(_decode(signature), signature_payload(method, raw_path, timestamp, nonce, epoch, body))
        except (ValueError, KeyError, TypeError, InvalidSignature) as exc:
            raise SignatureError(401, "unauthorized", "Invalid runtime request signature") from exc
        if epoch != runtime_epoch:
            raise SignatureError(409, "stale_cursor", "Runtime epoch changed")
        with self._lock:
            now = self._clock()
            self._nonces = {k: expires for k, expires in self._nonces.items() if expires > now}
            # Nonce uniqueness applies across keys during key rotation as well.
            if nonce in self._nonces:
                raise SignatureError(409, "nonce_replayed", "Runtime nonce has already been used")
            if len(self._nonces) >= 65536:
                raise SignatureError(429, "runtime_busy", "Runtime replay cache is full")
            self._nonces[nonce] = now + 61
        return self._roles[key_id]


def _decode(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("invalid base64url")
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
