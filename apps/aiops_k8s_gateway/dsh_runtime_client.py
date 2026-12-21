"""Signed, TLS-verified one-way Gateway client for the dsh bridge."""

from __future__ import annotations

import base64
from http.client import HTTPResponse
import io
import json
import math
import secrets
import ssl
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib import error, request
from urllib.parse import quote, urlencode, urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.contracts.dsh import (
    DshContractError, canonical_json, decode_cursor, signature_payload, validate,
)
from aiops.contracts.dsh_change_planning import MAX_PLANNING_RESULT_BYTES


class DshRuntimeError(ValueError):
    def __init__(self, code: str, message: str, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.code, self.uncertain = code, uncertain


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DshRuntimeClient:
    def __init__(
        self, base_url: str, key_id: str, signing_key: Ed25519PrivateKey, *,
        ca_file: str | None = None, timeout: float = 10,
        clock: Callable[[], float] = time.time,
        nonce: Callable[[], str] = lambda: secrets.token_hex(16),
        opener: Any = None,
    ) -> None:
        parsed = urlsplit(base_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
                or not key_id or len(key_id) > 200 or not isinstance(signing_key, Ed25519PrivateKey)):
            raise DshRuntimeError("runtime_unavailable", "Invalid dsh transport configuration")
        self._base_url, self._key_id, self._key = base_url.rstrip("/"), key_id, signing_key
        self._timeout, self._clock, self._nonce = timeout, clock, nonce
        self._opener = opener or request.build_opener(
            request.ProxyHandler({}), _NoRedirect(),
            request.HTTPSHandler(context=ssl.create_default_context(cafile=ca_file)),
        )

    @classmethod
    def from_config(cls, *, base_url: str, key_id: str, private_key_path: str, ca_file: str | None = None,
                    timeout=10, deadline=None, monotonic=time.monotonic):
        try:
            cls._remaining(deadline, monotonic)
            key = serialization.load_pem_private_key(Path(private_key_path).read_bytes(), password=None)
            cls._remaining(deadline, monotonic)
            client = cls(base_url, key_id, key, ca_file=ca_file, timeout=timeout)
            cls._remaining(deadline, monotonic)
            return client
        except DshRuntimeError:
            raise
        except (OSError, ValueError, TypeError, ssl.SSLError) as exc:
            raise DshRuntimeError("runtime_unavailable", "dsh transport is not configured") from exc

    def health(self, *, require_ready: bool = True, deadline=None, monotonic=time.monotonic) -> dict[str, Any]:
        value = self._call("GET", "/internal/v1/health", "DshRuntimeHealth",
                           deadline=deadline, monotonic=monotonic)
        if require_ready and value["ready"] is not True:
            raise DshRuntimeError("runtime_unavailable", "dsh runtime is not ready")
        return value

    @staticmethod
    def _remaining(deadline, monotonic):
        if deadline is None:
            return float("inf")
        if type(deadline) not in (int, float) or not math.isfinite(deadline):
            raise DshRuntimeError("runtime_unavailable", "Invalid health deadline")
        remaining = deadline - monotonic()
        if not math.isfinite(remaining) or remaining <= 0:
            raise DshRuntimeError("runtime_unavailable", "Health preparation deadline exceeded")
        return remaining

    def submit(self, native_id: str, payload: dict[str, Any], *, tool_grant: dict | None = None) -> dict[str, Any]:
        validate("DshRuntimeInput", payload)
        wire = payload if tool_grant is None else {**payload, "tool_grant": validate("DshToolGrant", tool_grant)}
        value = self._call(
            "POST", self._session_path(native_id) + "/inputs", "DshRuntimeReceipt",
            epoch=payload["runtime_epoch"], payload=wire,
        )
        if (value["native_id"] != native_id or value["operation_id"] != payload["operation_id"]
                or value["capacity_class"] != payload["capacity_class"]
                or value["runtime_epoch"] != payload["runtime_epoch"] or value["model_revision"] != payload["model_revision"]):
            raise DshRuntimeError("invalid_runtime_response", "Invalid dsh receipt association", uncertain=True)
        return value

    def cancel(self, native_id: str, payload: dict) -> dict:
        validate("DshRuntimeCancel", payload)
        try:
            return self._call("POST", self._session_path(native_id) + "/cancel", "DshCancelResult",
                              epoch=payload["runtime_epoch"], payload=payload)
        except DshRuntimeError as exc:
            # The verifier rejects the frozen epoch before reaching the route.
            # This is a terminal stale action, never permission to sign it anew.
            if exc.code == "stale_cursor":
                return {"cancelled": False, "reason": "stale"}
            raise

    def view(self, native_id: str, *, runtime_epoch: str) -> dict[str, Any]:
        value = self._call("GET", self._session_path(native_id), "DshRuntimeView", epoch=runtime_epoch)
        self._association(value, native_id)
        if value["runtime_epoch"] != runtime_epoch:
            raise DshRuntimeError("stale_cursor", "Runtime epoch changed")
        try:
            decode_cursor(value["cursor"], native_id=native_id, runtime_epoch=runtime_epoch)
        except DshContractError as exc:
            raise DshRuntimeError("invalid_runtime_response", "Invalid dsh progress cursor") from exc
        return value

    def history(self, native_id: str, *, runtime_epoch: str, after: str | None = None, limit: int = 50) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise DshContractError("Invalid history limit")
        if after is not None:
            decode_cursor(after, native_id=native_id, runtime_epoch=runtime_epoch)
        params = {"limit": str(limit), **({"after": after} if after is not None else {})}
        value = self._call("GET", self._session_path(native_id) + "/history?" + urlencode(params),
                           "DshRuntimeHistory", epoch=runtime_epoch)
        self._association(value, native_id)
        if value["next_cursor"] is not None:
            try:
                decode_cursor(value["next_cursor"], native_id=native_id, runtime_epoch=runtime_epoch)
            except DshContractError as exc:
                raise DshRuntimeError("invalid_runtime_response", "Invalid dsh history cursor") from exc
        return value

    def trace(self, native_id: str, *, runtime_epoch: str, event_seq: int | None = None) -> dict[str, Any]:
        if event_seq is not None and (type(event_seq) is not int or event_seq < 0):
            raise DshContractError("Invalid event sequence")
        suffix = "/trace" + ("?" + urlencode({"event_seq": event_seq}) if event_seq is not None else "")
        value = self._call("GET", self._session_path(native_id) + suffix, "DshRuntimeTrace", epoch=runtime_epoch)
        self._association(value, native_id)
        return value

    def change_plan_result(self, native_id: str, *, runtime_epoch: str) -> dict[str, Any]:
        value = self._call(
            "GET", self._session_path(native_id) + "/change-plan-result", "DshRuntimeChangePlanView",
            epoch=runtime_epoch, response_budget=MAX_PLANNING_RESULT_BYTES,
        )
        self._association(value, native_id)
        if value["runtime_epoch"] != runtime_epoch:
            raise DshRuntimeError("stale_cursor", "Runtime epoch changed")
        return value

    @staticmethod
    def _session_path(native_id: str) -> str:
        if not isinstance(native_id, str) or not 1 <= len(native_id) <= 200:
            raise DshContractError("Invalid native ID")
        return "/internal/v1/sessions/" + quote(native_id, safe="")

    @staticmethod
    def _association(value: dict, native_id: str) -> None:
        if value["native_id"] != native_id:
            raise DshRuntimeError("invalid_runtime_response", "Invalid dsh session association")

    def _read_body(self, response, limit, *, deadline, monotonic):
        if deadline is None:
            return response.read(limit)
        try:
            self._remaining(deadline, monotonic)
            body = response.fp if isinstance(response, error.HTTPError) else response
            if isinstance(body, io.BytesIO):
                # The controlled in-memory Adapter has no blocking transport.
                raw = response.read(limit)
            elif isinstance(body, HTTPResponse):
                raw = bytearray()
                if body.fp is not None:
                    transport = body.fp.raw
                    original_readinto = transport.readinto
                    def budgeted_readinto(buffer):
                        try:
                            remaining = self._remaining(deadline, monotonic)
                            transport._sock.settimeout(min(self._timeout, remaining))
                            count = original_readinto(buffer)
                            self._remaining(deadline, monotonic)
                            return count
                        except DshRuntimeError as exc:
                            # Chunk-size parsing catches ValueError; preserve a
                            # transport timeout instead of misclassifying it.
                            raise TimeoutError("Health body deadline exceeded") from exc
                    # One chunked read1 can read size lines and trailers repeatedly.
                    # Scope the guard to this response's actual socket-backed reads.
                    transport.readinto = budgeted_readinto
                    try:
                        while body.fp is not None and len(raw) < limit:
                            self._remaining(deadline, monotonic)
                            part = body.read1(min(64 * 1024, limit - len(raw)))
                            self._remaining(deadline, monotonic)
                            if not part:
                                break
                            raw.extend(part)
                    finally:
                        transport.readinto = original_readinto
            else:
                raise DshRuntimeError("runtime_unavailable", "Health body transport cannot enforce a deadline")
            self._remaining(deadline, monotonic)
            return bytes(raw)
        except (OSError, AttributeError) as exc:
            response.close()
            raise DshRuntimeError("runtime_unavailable", "Health body transport is unavailable") from exc
        except BaseException:
            response.close()
            raise

    def _call(
        self, method: str, path: str, schema: str, *, epoch: str | None = None,
        payload: dict | None = None, response_budget: int = 1024 * 1024,
        deadline=None, monotonic=time.monotonic,
    ) -> dict[str, Any]:
        body = canonical_json(payload) if payload is not None else b""
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if epoch is not None:
            timestamp, nonce = str(int(self._clock())), self._nonce()
            signature = self._key.sign(signature_payload(method, path, timestamp, nonce, epoch, body))
            headers.update({
                "X-AIOps-Key-Id": self._key_id, "X-AIOps-Timestamp": timestamp,
                "X-AIOps-Nonce": nonce, "X-AIOps-Runtime-Epoch": epoch,
                "X-AIOps-Signature": base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii"),
            })
        outbound = request.Request(self._base_url + path, data=body if payload is not None else None,
                                   headers=headers, method=method)
        try:
            with self._opener.open(outbound, timeout=min(self._timeout, self._remaining(deadline, monotonic))) as response:
                if response.status not in ({200, 202} if method == "POST" else {200}):
                    raise DshRuntimeError("invalid_runtime_response", "Invalid dsh HTTP status", uncertain=method == "POST")
                raw = self._read_body(response, response_budget + 1, deadline=deadline, monotonic=monotonic)
                if len(raw) > response_budget:
                    raise ValueError("oversized response")
                value = validate(schema, json.loads(raw))
                self._remaining(deadline, monotonic)
                return value
        except error.HTTPError as exc:
            if path == "/internal/v1/health" and exc.code == 503:
                try:
                    raw = self._read_body(exc, 64 * 1024, deadline=deadline, monotonic=monotonic)
                    value = validate("DshRuntimeHealth", json.loads(raw))
                    self._remaining(deadline, monotonic)
                    return value
                except (ValueError, TypeError):
                    raise DshRuntimeError("runtime_unavailable", "Invalid runtime health") from exc
            result = None
            try:
                raw = self._read_body(exc, 64 * 1024 + 1, deadline=deadline, monotonic=monotonic)
                if len(raw) > 64 * 1024:
                    raise ValueError("oversized error")
                result = validate("DshRuntimeError", json.loads(raw))
                self._remaining(deadline, monotonic)
                code = result["error"]["code"]
            except DshRuntimeError:
                raise
            except (ValueError, TypeError):
                code = "invalid_runtime_response"
            allowed = {"runtime_busy", "stale_cursor", "input_in_progress", "idempotency_conflict",
                       "profile_mismatch", "plugin_not_admitted", "dispatch_uncertain",
                       "image_input_unsupported", "image_delivery_incomplete", "native_input_too_large",
                       "history_unavailable", "history_capacity_exceeded", "provider_not_ready", "model_revision_mismatch", "runtime_unavailable"}
            allowed.update({"planning_result_too_large", "planning_input_too_large", "invalid_plan"})
            if exc.code in {401, 403} or code not in allowed:
                code = "invalid_runtime_response"
            proof = result.get("admission") if result is not None else None
            exact_rejection = (400 <= exc.code < 600 and exc.code not in {401, 403}
                and exc.geturl() == outbound.full_url and payload is not None and proof is not None
                and path == self._session_path(proof["native_id"]) + "/inputs"
                and all(proof[key] == payload[key] for key in ("operation_id", "runtime_epoch", "capacity_class", "model_revision", "profile_digest"))
                and result.get("operation_id", proof["operation_id"]) == proof["operation_id"])
            # HTTP status/code alone cannot prove that this input never ran,
            # including a replay rejected before Admission after a restart.
            raise DshRuntimeError(code, "dsh request failed", uncertain=method == "POST" and (
                code in {"dispatch_uncertain", "invalid_runtime_response"}
                or not exact_rejection)) from exc
        except DshRuntimeError:
            raise
        except (OSError, TimeoutError, error.URLError) as exc:
            raise DshRuntimeError("dispatch_uncertain" if method == "POST" else "runtime_unavailable",
                                  "dsh runtime is unavailable", uncertain=method == "POST") from exc
        except (ValueError, TypeError, RecursionError) as exc:
            raise DshRuntimeError("invalid_runtime_response", "Invalid dsh response", uncertain=method == "POST") from exc
