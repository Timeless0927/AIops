"""Short-lived file IPC to the resident Host's native sessionQuery service."""
from __future__ import annotations

from .lifecycle_operations import LifecycleOperations
from .lifecycle_budget import Deadline, DeadlineExpired
import json
import math
from pathlib import Path
import threading
import time
import uuid

HISTORY_NOTIFICATION = "aiops.dsh.native-history.result"


class NativeHistoryError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


class NativeHistoryBridge:
    """No session files or result storage: requests are deleted after each read."""

    def __init__(self, bridge_dir: Path | str, *, sessions_root=None, max_session_bytes=16*1024*1024,
                 min_free_bytes=256*1024*1024, operations=None, web_access=None) -> None:
        self.operations = operations or LifecycleOperations()
        self.bridge_dir = Path(bridge_dir).resolve()
        self.request_dir = self.bridge_dir / "requests"
        self.patch_path = self.bridge_dir / "history.patch.yml"
        self._query_lock = threading.Lock()
        self._subscriptions = {}
        self._subscriptions_lock = threading.Lock()
        self._retirement_lock = threading.Lock()
        self.sessions_root = Path(sessions_root).resolve() if sessions_root is not None else None
        self.max_session_bytes, self.min_free_bytes = max_session_bytes, min_free_bytes
        self.web_access = web_access

    def prepare(self) -> Path:
        self.request_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.request_dir.chmod(0o700)
        self.close()
        plugin = Path(__file__).with_name("native_history_query.js").resolve()
        self.patch_path.write_text(
            "- insert:\n"
            "    - id: aiops-runtime-session-query-sqlite\n"
            "      name: '@deepseek-ai/dsh-session-query-sqlite'\n"
            "      config: {path: ':memory:', openAt: never}\n"
            "    - id: aiops-runtime-native-history-query\n"
            f"      name: {json.dumps(str(plugin))}\n"
            "      config:\n"
            f"        requestDir: {json.dumps(str(self.request_dir))}\n"
            + (f"        sessionsRoot: {json.dumps(str(self.sessions_root))}\n"
               f"        maxSessionBytes: {self.max_session_bytes}\n"
               f"        minFreeBytes: {self.min_free_bytes}\n" if self.sessions_root is not None else "")
            + ("    - id: aiops-web-access\n"
               f"      name: {json.dumps(str(Path(__file__).with_name('web_access') / 'index.mjs'))}\n"
               "      config:\n"
               f"        keyFile: {json.dumps(str(self.web_access.key_file))}\n"
               f"        grantsFile: {json.dumps(str(self.web_access.grants_file))}\n"
               if self.web_access is not None else "")
        )
        return self.patch_path

    def query(self, client, session_id: str, *, timeout_seconds: float,
              kind: str = "view", after_seq: int = -1, limit: int = 50,
              event_seq: int | None = None) -> dict:
        if kind not in {"view", "history", "trace", "preflight", "change_plan", "host_endpoint"} or not 1 <= limit <= 100:
            raise ValueError("invalid native query")
        if type(after_seq) is not int or after_seq < -1:
            raise ValueError("invalid native cursor")
        if event_seq is not None and (type(event_seq) is not int or event_seq < 0):
            raise ValueError("invalid native event sequence")
        if (not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError("invalid native query timeout")
        stage = self.operations.deadline(float(timeout_seconds))
        budget = Deadline(stage.expires_at, min(stage.work_until, stage.expires_at-min(.1, timeout_seconds/4)),
                          stage.clock, stage.root)
        budget.check()
        if self.operations.snapshot()["expired"]:
            raise NativeHistoryError("history_unavailable", "Previous history I/O remains unresolved")
        deadline = budget.work_until
        if not self._query_lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise NativeHistoryError("history_unavailable", "Native history query timed out")
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NativeHistoryError("history_unavailable", "Native history query timed out")
            with self.operations.scope(budget.cleanup()):
                return self.operations.call(self, "history-io",
                    lambda: self._query(client, session_id, budget, kind, after_seq, limit, event_seq))
        except DeadlineExpired:
            raise NativeHistoryError("history_unavailable", "Native history query timed out") from None
        finally:
            self._query_lock.release()

    def _query(self, client, session_id, budget, kind, after_seq, limit, event_seq):
        request_id = uuid.uuid4().hex
        path = self.request_dir / f"request-{request_id}.json"
        temporary = path.with_suffix(".tmp")
        response = None

        def matches(notification):
            return (notification.method == HISTORY_NOTIFICATION
                    and notification.payload.get("requestId") == request_id)

        def capture(notification):
            nonlocal response
            if matches(notification):
                response = notification.payload

        def acquired(value):
            with self._subscriptions_lock:
                self._subscriptions[request_id] = value
        with self.operations.scope(budget):
            subscription = self.operations.call(self, "history-subscribe",
                lambda: client.subscribe_notifications(matches), acquired=acquired)
        try:
            with self.operations.scope(budget):
                self.operations.check()
            temporary.write_text(json.dumps({
                "requestId": request_id, "sessionId": session_id, "kind": kind,
                "afterSeq": after_seq, "limit": limit, "eventSeq": event_seq,
            }))
            temporary.chmod(0o600)
            temporary.replace(path)
            deadline = budget.work_until
            while response is None:
                with self.operations.scope(budget):
                    self.operations.call(subscription, "history-drain", lambda: subscription.drain(capture))
                if time.monotonic() >= deadline:
                    raise NativeHistoryError("history_unavailable", "Native history query timed out")
                if response is None:
                    time.sleep(0.01)
            if response.get("ok") is not True:
                code = response.get("code")
                if code not in {"not_found", "invalid_request", "projection_too_large",
                                "history_capacity_exceeded", "storage_capacity_exceeded", "planning_result_too_large"}:
                    code = "history_unavailable"
                error = NativeHistoryError(code, "Native history query failed")
                error.native_code = response.get("code")
                raise error
            result = response.get("result")
            if not isinstance(result, dict) or result.get("native_id") != session_id:
                raise NativeHistoryError("history_unavailable", "Invalid native history response")
            if kind == "change_plan":
                from .change_planning import project_native_result
                result = project_native_result(result)
            return result
        finally:
            with self.operations.scope(budget.cleanup(), cleanup=True):
                self._retire_subscription(request_id, subscription)
            temporary.unlink(missing_ok=True)
            path.unlink(missing_ok=True)

    def close(self) -> None:
        with self.operations.scope(self.operations.cleanup_deadline(10), cleanup=True):
            with self._subscriptions_lock:
                subscriptions = tuple(self._subscriptions.items())
            for identifier, subscription in subscriptions:
                self._retire_subscription(identifier, subscription)
            self.operations.call(self, "history-files", self._clean_files)
            running = self.operations.snapshot(self)["running"]
            with self._subscriptions_lock:
                remaining = bool(self._subscriptions)
            if running or remaining:
                raise DeadlineExpired("History subscription acquisition remains unresolved")
            self.operations.collect(self)

    def _retire_subscription(self, identifier, subscription):
        deadline = self.operations.cleanup_deadline(10)
        if not self._retirement_lock.acquire(timeout=deadline.remaining()):
            raise DeadlineExpired("History subscription retirement is busy")
        try:
            with self._subscriptions_lock:
                owned = self._subscriptions.get(identifier) is subscription
            if owned:
                self.operations.call(subscription, "history-close", subscription.close)
                with self._subscriptions_lock:
                    self._subscriptions.pop(identifier, None)
        finally:
            self._retirement_lock.release()

    def _clean_files(self):
        if self.request_dir.exists():
            for path in self.request_dir.glob("request-*.*"):
                path.unlink(missing_ok=True)
