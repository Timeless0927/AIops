"""Pure single-slot session tool admission; caller serializes all access."""
from collections.abc import Mapping
from dataclasses import dataclass
import copy
import re

from aiops.contracts.dsh import validate
from aiops.contracts.dsh_tool_proxy import MAX_GRANT_IN_FLIGHT


@dataclass(frozen=True)
class Admission:
    plugin_request_id: str
    call: dict

    @property
    def request_id(self):
        return self.call["request_id"]


@dataclass(frozen=True)
class Rejection:
    code: str


class ToolCallGate:
    def __init__(self, *, request_id_factory, max_in_flight=MAX_GRANT_IN_FLIGHT):
        self._request_id_factory = request_id_factory
        self._max_in_flight = max_in_flight
        self.clear()

    def bind(self, native_id: str, grant: dict | None, *, input_operation_id: str):
        self.clear()
        if not isinstance(input_operation_id, str) or not 1 <= len(input_operation_id) <= 200:
            raise ValueError("Invalid parent input operation")
        self._native_id = native_id
        self._input_operation_id = input_operation_id
        if grant is not None:
            self._grant = copy.deepcopy(validate("DshToolGrant", grant))

    def manifest(self):
        """Return only the validated public catalog, never the capability."""
        return copy.deepcopy({key: self._grant[key] if self._grant else []
                              for key in ("tools", "skills")})

    def unbind(self):
        self.clear()

    def clear(self):
        self._native_id = self._grant = self._input_operation_id = None
        self._budget_error = None
        self._pending = set()

    def admit(self, request: Mapping, *, now: float) -> Admission | Rejection:
        if not isinstance(request, Mapping) or set(request) != {
                "requestId", "sessionId", "callId", "hasParent", "name", "version", "args"}:
            return Rejection("invalid_request")
        if not isinstance(request["requestId"], str) or not re.fullmatch(r"[0-9a-f]{32}", request["requestId"]):
            return Rejection("invalid_request")
        if self._grant is None or self._native_id != request["sessionId"]:
            return Rejection("capability_denied")
        if not any((item["name"], item["version"]) == (request["name"], request["version"])
                   for item in self._grant["tools"]):
            return Rejection("tool_not_allowed")
        if self._budget_error:
            return Rejection(self._budget_error)
        if len(self._pending) >= self._max_in_flight:
            return Rejection("tool_busy")
        call = {"capability": self._grant["capability"], "native_id": self._native_id,
                "input_operation_id": self._input_operation_id,
                "request_id": self._request_id_factory(), "tool_call_id": request["callId"],
                "tool": request["name"], "tool_version": request["version"], "arguments": request["args"]}
        try:
            validate("DshToolCallRequest", call)
        except (ValueError, TypeError):
            return Rejection("invalid_request")
        if call["request_id"] in self._pending:
            return Rejection("request_replayed")
        self._pending.add(call["request_id"])
        return Admission(request["requestId"], copy.deepcopy(call))

    def settle(self, request_id: str):
        self._pending.discard(request_id)

    def record_denial(self, request_id: str, code: str):
        if request_id in self._pending and code in {"session_budget_exhausted", "grant_expired", "budget_exhausted"}:
            priority = {"session_budget_exhausted": 0, "grant_expired": 1, "budget_exhausted": 2}
            if self._budget_error is None or priority[code] < priority[self._budget_error]:
                self._budget_error = code
