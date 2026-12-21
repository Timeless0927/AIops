"""Small adapter around the published DeepSeek Harness Python SDK.

The SDK remains the owner of the model loop, session persistence and native
events.  This module only owns process construction, explicit user actions and
an in-memory projection of one SDK call's returned data.  It deliberately has
no HTTP, Gateway, Connector or business-authorization dependency.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import contextmanager
from .lifecycle_operations import LifecycleOperations
from .lifecycle_budget import DeadlineExpired
from dataclasses import dataclass
import copy
import importlib.metadata
import json
import math
import os
from pathlib import Path
import shlex
import stat
import threading
import tempfile
import sys
from typing import Any, Protocol

from aiops.contracts.dsh import MAX_MESSAGE_INPUT_BYTES
from aiops.contracts.dsh_model_provider import DEFAULT_CONTEXT_WINDOW_TOKENS, DEFAULT_MAX_OUTPUT_TOKENS, validate_token_limits

DSH_RELEASE = "0.2.1rc2"
DSH_SDK_DISTRIBUTION = "deepseek-harness-sdk"
DSH_RUNTIME_DISTRIBUTION = "deepseek-harness-runtime-bin"
JsonObject = dict[str, Any]
NotificationData = Mapping[str, Any]
NotificationSink = Callable[[NotificationData], None]


class DshRuntimeError(RuntimeError):
    """A deterministic adapter failure with a local, non-HTTP error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class DshRuntimeConfig:
    """Trusted process configuration supplied by deployment assembly.

    Paths are resolved once at construction.  ``base_url`` and ``api_key``
    are optional model-transport settings; callers must never use them for a
    Gateway, Connector, user or Kubernetes credential.
    """

    dsh_home: Path | str
    workspace: Path | str
    profile: str = "sdk-minimal"
    provider: str = "deepseek-official"
    model: str = "deepseek-v4-flash"
    runtime_cwd: Path | str | None = None
    runtime_dir: Path | str | None = None
    tmp_dir: Path | str | None = None
    base_url: str | None = None
    api_key: str | None = None
    reasoning_effort: str | None = None
    max_tokens: int | None = None
    request_timeout_seconds: float | None = 300.0
    initialize_timeout_seconds: float = 30.0
    shutdown_timeout_seconds: float = 5.0
    extra_patches: tuple[Path | str, ...] = ()
    dsh_bin: Path | str | None = None
    native_openai: bool = False
    initialize_model: bool = True
    image_input_supported: bool = False
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    runtime_epoch: str | None = None

    def __post_init__(self) -> None:
        validate_token_limits(self.context_window_tokens, self.max_output_tokens)
        if self.runtime_epoch is not None:
            _require_id(self.runtime_epoch, "runtime_epoch")
        for field_name in ("dsh_home", "workspace", "runtime_cwd", "runtime_dir", "tmp_dir", "dsh_bin"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, _absolute_path(value))
        object.__setattr__(self, "extra_patches", tuple(_absolute_path(p) for p in self.extra_patches))
        if not self.profile.strip() or not self.provider.strip() or not self.model.strip():
            raise ValueError("dsh profile, provider and model must be non-empty")
        for name in ("initialize_timeout_seconds", "shutdown_timeout_seconds"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        if self.request_timeout_seconds is not None and self.request_timeout_seconds <= 0:
            raise ValueError("request_timeout_seconds must be positive when set")
        if self.max_tokens is not None and self.max_tokens <= 0:
            raise ValueError("max_tokens must be positive when set")
        if self.reasoning_effort is not None and not self.reasoning_effort.strip():
            raise ValueError("reasoning_effort must be non-empty when set")

    @property
    def resolved_runtime_dir(self) -> Path:
        return self.runtime_dir or self.dsh_home / ".aiops-runtime"

    @property
    def resolved_tmp_dir(self) -> Path:
        return self.tmp_dir or self.resolved_runtime_dir / "tmp"

    @property
    def resolved_runtime_cwd(self) -> Path:
        return self.runtime_cwd or self.workspace


@dataclass(frozen=True, slots=True)
class DshTurnResult:
    """In-memory data returned by one explicit SDK turn."""

    session_id: str
    final_response: str
    finish_reason: str | None
    events: tuple[JsonObject, ...]
    notifications: tuple[JsonObject, ...]


@dataclass(frozen=True, slots=True)
class DshResumeResult:
    session_id: str


class _HistoryBridge(Protocol):
    def prepare(self) -> Path: ...

    def query(self, client: Any, session_id: str, *, timeout_seconds: float) -> Mapping[str, Any]: ...

    def close(self) -> None: ...


class DshSdkAdapter:
    """Own one resident official SDK subprocess and explicit session actions."""

    def __init__(
        self,
        config: DshRuntimeConfig,
        *,
        history_bridge: _HistoryBridge | None = None,
        harness_factory: Callable[..., Any] | None = None,
        version_provider: Callable[[str], str] | None = None,
        operations=None,
        lease=None,
        web_access=None,
    ) -> None:
        self.operations = operations or LifecycleOperations()
        self.config = config
        if harness_factory is None and lease is None:
            raise ValueError("The real SDK requires a NativeRoot lease")
        if lease is not None and lease.root.directory != config.dsh_home / ".aiops-native":
            raise ValueError("Native lease must fence this official sessions root")
        self.lease = lease
        self._real_launch = harness_factory is None
        if web_access is not None and (history_bridge is not None or config.profile != 'aiops-web'):
            raise ValueError('Host access requires the default aiops-web history bridge')
        self._history = history_bridge or _default_history_bridge(config.resolved_runtime_dir,
            config.dsh_home / "sessions", self.operations, web_access=web_access)
        self._harness_factory = harness_factory or _default_harness_factory
        self._version_provider = version_provider or importlib.metadata.version
        self._harness: Any | None = None
        self._harness_ready = False
        self._failure: BaseException | None = None
        self._sessions: dict[str, Any] = {}
        self._session_locks: dict[str, threading.Lock] = {}
        self._state_lock = threading.RLock()
        self._closed = threading.Event()
        self._web_endpoint = None

    @contextmanager
    def _state(self):
        deadline = self.operations.deadline(30)
        if not self._state_lock.acquire(timeout=deadline.remaining()):
            raise DeadlineExpired("SDK state remains busy")
        try:
            yield
        finally:
            self._state_lock.release()

    @property
    def client(self):
        with self._state():
            client = self._require_harness().client
            self._check_open()
            return client

    def _check_open(self) -> None:
        self.operations.check()
        if self._closed.is_set():
            raise DshRuntimeError("runtime_closed", "Native adapter is permanently closed")
        if self._failure is not None:
            raise DshRuntimeError("runtime_unavailable", "Native SDK ownership is unresolved") from self._failure

    def _cleanup(self) -> list[BaseException]:
        """Attempt both resources; an opaque return never certifies native exit."""
        errors = []
        resources = [r for r in (self._harness, self._history) if r is not None]
        deadline = self.operations.cleanup_deadline(self.config.shutdown_timeout_seconds)
        # Leave a fixed tail for native retirement even when opaque SDK close blocks.
        sdk_deadline = deadline.limited_by(deadline.remaining() / 2) if self.lease else deadline
        with self.operations.scope(sdk_deadline, cleanup=True):
            for resource in resources:
                try:
                    if resource is self._harness and self.lease is not None:
                        self.lease.closing = True  # Includes not-yet-started close attempts.
                    self.operations.call(resource, "sdk-cleanup", resource.close, wait=False)
                except BaseException as error:
                    errors.append(error)
            for resource in resources:
                try:
                    if self.operations.call(resource, "sdk-cleanup", resource.close) is False:
                        raise DshRuntimeError("runtime_unavailable", "Native SDK cleanup is incomplete")
                except BaseException as error:
                    errors.append(error)
        if self.lease is not None:
            # Completed attempts have delivered their acquired handles. A late
            # factory published outside this cleanup snapshot needs another pass.
            for owner in (self, *resources):
                self.operations.collect(owner)
            self.lease.closing = bool(self.operations.snapshot(self)["pending"]
                or self._harness is not None and self._harness not in resources
                or any(self.operations.snapshot(resource)["pending"] for resource in resources))
            # Launch/close attempts keep their original lease until truly finished.
            outcome = self.lease.root.retire(self.lease, deadline=deadline)
            if outcome != "retired":
                errors.append(DshRuntimeError("runtime_unavailable", "Native lease retirement is unknown"))
        return errors

    def _fail(self, error: BaseException) -> None:
        if self._failure is None:
            self._failure = error
        self._harness_ready = False

    def start(self) -> None:
        with self.operations.scope(self.operations.deadline(self.config.initialize_timeout_seconds)):
            """Start once; retain acquired resources if initialization is uncertain."""
            with self._state():
                self._check_open()
                if self._harness_ready:
                    return
                if self._harness is not None:
                    raise DshRuntimeError("runtime_unavailable", "Native SDK initialization is in progress")
                # Pure release rejection acquires nothing and remains retryable.
                self.operations.call(self, "verify-release", self._verify_release)
                try:
                    for directory in (self.config.dsh_home, self.config.dsh_home / "sessions",
                                      self.config.workspace, self.config.resolved_runtime_cwd,
                                      self.config.resolved_runtime_dir, self.config.resolved_tmp_dir):
                        directory.mkdir(parents=True, exist_ok=True)
                        with tempfile.TemporaryFile(dir=directory):
                            pass
                    (self.config.resolved_tmp_dir / "home").mkdir(exist_ok=True)
                    (self.config.resolved_tmp_dir / "cache").mkdir(exist_ok=True)
                    history_patch = self.operations.call(self._history, "prepare", self._history.prepare)
                    kwargs = self.operations.call(self, "harness-options", lambda: self._harness_kwargs(history_patch))
                    self._check_open()
                    self.operations.call(self, "harness-factory", lambda: self._harness_factory(**kwargs),
                                         acquired=lambda value: setattr(self, "_harness", value))
                    self._check_open()
                    def start_host():
                        self._check_open()
                        if self._real_launch:
                            with self.lease.root.launching(self.lease):
                                return self._start_host()
                        return self._start_host()
                    result = self.operations.call(self._harness, "host-start", start_host)
                    if result is False:
                        raise DshRuntimeError("runtime_unavailable", "Native SDK initialization is incomplete")
                    if self.config.profile == 'aiops-web':
                        from .web_routing import HostWebEndpoint
                        observed = self._history.query(self._harness.client, 'aiops-host-endpoint',
                            kind='host_endpoint', timeout_seconds=self.operations.current_deadline().remaining())
                        process = getattr(self._harness.client, '_proc', None)
                        if process is None or observed.get('pid') != process.pid:
                            raise DshRuntimeError('runtime_unavailable', 'Host endpoint owner mismatch')
                        self._web_endpoint = HostWebEndpoint(observed['origin'], process.pid,
                            self.lease.token if self.lease is not None else None)
                    self._harness_ready = True
                    self._check_open()
                except BaseException as error:
                    self._fail(error)
                    errors = [failure for failure in self._cleanup() if failure is not error]
                    if errors:
                        raise error from BaseExceptionGroup("Native SDK cleanup failed", errors)
                    raise

    def _start_host(self):
        result = self._harness.start() if self.config.initialize_model else self._harness.client.start()
        if self._real_launch:
            deadline = self.operations.current_deadline()
            self.lease.root.wait_ready(self.lease, deadline=deadline)
            # A published lease is not a callable Host. This public read handshake
            # also covers client.start(), which returns before exec/Host readiness.
            # A fresh absent ID proves read service availability without making
            # history-only startup depend on input free-space admission.
            from .native_history import NativeHistoryError
            try:
                self._history.query(self._harness.client, "aiops-readiness-" + self.lease.token,
                                    kind="history", timeout_seconds=deadline.remaining())
            except NativeHistoryError as error:
                if error.code != "not_found":
                    raise
        return result

    def close(self) -> None:
        with self.operations.scope(self.operations.cleanup_deadline(self.config.shutdown_timeout_seconds), cleanup=True):
            """Close admission first; failed opaque handles remain available to retry."""
            self._closed.set()
            with self._state():
                self._harness_ready = False
                self._sessions.clear()
                errors = self._cleanup()
                pending = self.operations.snapshot(self)
                if pending["running"]:
                    errors.append(DeadlineExpired("SDK acquisition remains unresolved"))
                elif pending["pending"]:
                    # A factory may publish after the first cleanup snapshot.
                    # Account for its late handle before collecting its attempt.
                    errors.extend(self._cleanup())
                if errors:
                    self._fail(errors[0])
                    if len(errors) > 1:
                        raise errors[0] from BaseExceptionGroup("Native SDK cleanup failed", errors[1:])
                    raise errors[0]
                self.operations.collect(self)
                if self._failure is None:
                    # Preserve normal close semantics, without asserting exit/flush/fence.
                    self._harness = None

    @property
    def quiesced(self):
        """This adapter closed its lease and all owned local calls; not flush."""
        return (self._closed.is_set() and self._failure is None and self.lease is not None
                and self.lease.retired and self.operations.snapshot(self)["pending"] == 0)

    def submit(
        self,
        session_id: str,
        content: str,
        *,
        on_notification: NotificationSink | None = None,
    ) -> DshTurnResult:
        """Submit the first prompt for a native session.

        This method never resumes a persisted session and never retries an
        uncertain SDK call.  The Gateway decides whether an input is a start.
        """
        session_id = _require_id(session_id, "session_id")
        _require_content(content)
        lock = self._session_lock(session_id)
        with lock:
            with self._state():
                if session_id in self._sessions:
                    raise DshRuntimeError("session_active", "native session is already owned by this adapter")
                harness = self._require_harness()
                session = harness.start_session(session_id)
                self._sessions[session_id] = session
            return self._run(session, content, on_notification)

    def resume(self, session_id: str) -> DshResumeResult:
        """Restore a persisted native session without sending a prompt."""
        session_id = _require_id(session_id, "session_id")
        lock = self._session_lock(session_id)
        with lock:
            with self._state():
                if session_id in self._sessions:
                    raise DshRuntimeError("session_active", "native session is already owned by this adapter")
                session = self._require_harness().resume_session(session_id)
                self._sessions[session_id] = session
        return DshResumeResult(session_id=session_id)

    def continue_session(
        self,
        session_id: str,
        content: str,
        *,
        on_notification: NotificationSink | None = None,
    ) -> DshTurnResult:
        """Send an explicitly requested continuation on the same native ID."""
        session_id = _require_id(session_id, "session_id")
        _require_content(content)
        lock = self._session_lock(session_id)
        with lock:
            with self._state():
                self._check_open()
                session = self._sessions.get(session_id)
                if session is None:
                    # This is part of the explicit continue operation after a
                    # process restart, never a background recovery/retry.
                    session = self._require_harness().resume_session(session_id)
                    self._sessions[session_id] = session
            return self._run(session, content, on_notification)

    def history(self, session_id: str, *, timeout_seconds: float | None = None) -> Mapping[str, Any]:
        with self.operations.scope(self.operations.deadline(10)):
            """Read native history through the Host bridge, without a prompt."""
            session_id = _require_id(session_id, "session_id")
            timeout = timeout_seconds if timeout_seconds is not None else self.config.request_timeout_seconds
            if timeout is None or timeout <= 0:
                raise ValueError("history timeout must be positive")
            harness = self._require_harness()
            return self._history.query(harness.client, session_id, timeout_seconds=timeout)

    def query(self, session_id: str, *, kind: str = "view", after_seq: int = -1,
              limit: int = 50, event_seq: int | None = None) -> dict:
        with self.operations.scope(self.operations.deadline(10)):
            return self._history.query(
                self._require_harness().client, _require_id(session_id, "session_id"),
                timeout_seconds=10, kind=kind, after_seq=after_seq, limit=limit, event_seq=event_seq,
            )

    def dispatch(self, session_id: str, content: str, *, action: str, images: tuple | list = (),
                 request_id: str | None = None) -> str:
        """Return only after the official SDK acknowledges inbox admission."""
        _require_content(content, maximum_bytes=MAX_MESSAGE_INPUT_BYTES)
        blocks = [{"type": "text", "text": content}, *images]
        if images and not self.config.image_input_supported:
            raise DshRuntimeError("image_input_unsupported", "Current model does not accept images")
        if len(json.dumps(blocks, ensure_ascii=False, separators=(",", ":")).encode()) > MAX_MESSAGE_INPUT_BYTES:
            raise DshRuntimeError("native_input_too_large", "Native content blocks exceed 8MiB")
        session_id = _require_id(session_id, "session_id")
        if request_id is not None:
            request_id = _require_id(request_id, "request_id")
        self.query(session_id, kind="preflight")
        with self._session_lock(session_id):
            harness = self._require_harness()
            if action == "start":
                if session_id in self._sessions:
                    raise DshRuntimeError("input_in_progress", "Session is already started")
                self._sessions[session_id] = harness.start_session(session_id)
            elif action == "continue":
                if session_id not in self._sessions:
                    self._sessions[session_id] = harness.resume_session(session_id)
            else:
                raise ValueError("invalid action")
            from pydantic import BaseModel, StrictStr

            class PromptResponse(BaseModel):
                messageId: StrictStr

            payload = {"sessionId": session_id, "contentBlocks": blocks}
            if request_id is not None:
                payload["requestId"] = request_id
            return harness.client.request("session/prompt", payload, response_model=PromptResponse).messageId

    def cancel(self, session_id: str, *, runtime_epoch: str, turn: int) -> dict:
        """Cancel only the matching live turn; never start/resume a Host or Session."""
        self._check_open()
        session_id = _require_id(session_id, "session_id")
        _require_id(runtime_epoch, "runtime_epoch")
        if type(turn) is not int or not 0 <= turn <= 2**53 - 1:
            raise ValueError("turn must be a non-negative safe integer start seq")
        if runtime_epoch != self.config.runtime_epoch:
            return {"cancelled": False, "reason": "stale"}
        with self._state():
            self._check_open()
            if not self._harness_ready or self._harness is None:
                return {"cancelled": False, "reason": "idle"}
            client = self._harness.client
        from pydantic import BaseModel, StrictBool
        from typing import Literal

        class CancelResponse(BaseModel):
            cancelled: StrictBool
            reason: Literal["idle", "stale"] | None = None

        result = client.request("session/cancel", {"sessionId": session_id,
            "runtime_epoch": runtime_epoch, "turn": turn}, response_model=CancelResponse)
        return result.model_dump(exclude_none=True)

    def wait(self, session_id: str, *, timeout_seconds: float | None = None) -> None:
        """Observe native completion; no prompt, resume, polling rerun or retry."""
        self._check_open()
        options = {}
        if timeout_seconds is not None:
            if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                    or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
                raise ValueError("timeout_seconds must be finite and positive when set")
            options["timeout_seconds"] = timeout_seconds
        from pydantic import BaseModel

        class EmptyResponse(BaseModel):
            pass

        self._require_harness().client.request(
            "session/wait", {"sessionId": session_id}, response_model=EmptyResponse, **options,
        )

    @property
    def alive(self) -> bool:
        # 0.2.1rc2 has no public process-status method. Reading the SDK-owned
        # Popen handle is confined to this adapter; it never starts recovery.
        harness = self._harness
        if self._closed.is_set() or self._failure is not None or not self._harness_ready or harness is None:
            return False
        process = getattr(harness.client, "_proc", None)
        return (not self._closed.is_set() and self._failure is None
                and process is not None and process.poll() is None
                and (self.lease is None or self.lease.root.held(self.lease)))

    def web_endpoint(self):
        """Observe this ready Host only; never start, probe, or retain it."""
        if (not self.alive or self._web_endpoint is None
                or self.lease is not None and self.lease.closing):
            from .web_routing import WebRouteError
            raise WebRouteError(503, 'web_route_unavailable')
        return self._web_endpoint

    def _run(self, session: Any, content: str, sink: NotificationSink | None) -> DshTurnResult:
        def receive(notification: Any) -> None:
            if sink is not None:
                sink(_notification_data(notification))

        self._check_open()
        result = session.run(content, on_notification=receive if sink is not None else None)
        return _project_turn(result)

    def _require_harness(self) -> Any:
        with self._state():
            self.start()
            self._check_open()
            assert self._harness is not None
            return self._harness

    def _session_lock(self, session_id: str) -> threading.Lock:
        with self._state():
            self._check_open()
            return self._session_locks.setdefault(session_id, threading.Lock())

    def _verify_release(self) -> None:
        try:
            sdk = self._version_provider(DSH_SDK_DISTRIBUTION)
            runtime = self._version_provider(DSH_RUNTIME_DISTRIBUTION)
        except importlib.metadata.PackageNotFoundError as exc:
            raise DshRuntimeError("runtime_dependency_missing", str(exc)) from exc
        if sdk != DSH_RELEASE or runtime != DSH_RELEASE:
            raise DshRuntimeError(
                "runtime_version_mismatch",
                f"expected dsh {DSH_RELEASE}, found sdk={sdk!r}, runtime={runtime!r}",
            )

    def _harness_kwargs(self, history_patch: Path) -> dict[str, Any]:
        storage_patch = self.config.resolved_runtime_dir / "storage.patch.yml"
        storage_patch.write_text("- id: sessions\n  config:\n    root: " +
                                 json.dumps(str(self.config.dsh_home / "sessions")) + "\n    compression: none\n")
        patches = (*self.config.extra_patches, storage_patch, history_patch)
        env = {
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "NO_COLOR": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(self.config.resolved_tmp_dir),
            "DEEPSEEK_BASE_URL": self.config.base_url or "",
            "DEEPSEEK_API_KEY": self.config.api_key or "",
            "AIOPS_DSH_RUNTIME_EPOCH": self.config.runtime_epoch or "",
        }
        if self.lease is not None:
            env.update(self.lease.env)
        if self.config.native_openai:
            provider_patch = self.config.resolved_runtime_dir / "model-route.patch.yml"
            provider_patch.write_text(
                "- id: llm-deepseek\n  disabled: true\n- id: llm-retry\n  disabled: true\n"
                "- insert:\n    - id: aiops-native-model\n      name: '@deepseek-ai/dsh-llm-pi-ai'\n"
                "      config:\n        providers:\n          " + json.dumps(self.config.provider) + ":\n"
                "            api: openai-completions\n            apiKeyEnv: AIOPS_MODEL_API_KEY\n"
                "            baseURL: " + json.dumps(self.config.base_url) + "\n"
                "            retryPolicy: {mode: normal, maxRetries: 0}\n"
                f"            streamIdleTimeoutMs: {(self.config.request_timeout_seconds + 30) * 1000:g}\n"
                "            models:\n              - id: " + json.dumps(self.config.model) + "\n"
                f"                contextWindow: {self.config.context_window_tokens}\n"
                f"                maxTokens: {self.config.max_output_tokens}\n"
                "                input: " + ("[text, image]" if self.config.image_input_supported else "[text]") + "\n")
            patches = (*patches, provider_patch)
            env.pop("DEEPSEEK_BASE_URL")
            env.pop("DEEPSEEK_API_KEY")
            env["AIOPS_MODEL_API_KEY"] = self.config.api_key or ""
        kwargs: dict[str, Any] = {
            "dsh_home": str(self.config.dsh_home),
            "cwd": str(self.config.workspace),
            "runtime_cwd": str(self.config.resolved_runtime_cwd),
            "profile": self.config.profile,
            "provider": self.config.provider,
            "model": self.config.model,
            "reasoning_effort": self.config.reasoning_effort,
            "max_tokens": self.config.max_tokens,
            "request_timeout_seconds": self.config.request_timeout_seconds,
            "initialize_timeout_seconds": self.config.initialize_timeout_seconds,
            "shutdown_timeout_seconds": self.config.shutdown_timeout_seconds,
            "env": env,
            "patches": tuple(str(p) for p in patches),
            "dsh_bin": str(self._clean_launch_wrapper()),
        }
        if self.config.base_url is not None and not self.config.native_openai:
            kwargs["base_url"] = self.config.base_url
        if self.config.api_key is not None and not self.config.native_openai:
            kwargs["api_key"] = self.config.api_key
        return kwargs

    def _clean_launch_wrapper(self) -> Path:
        """Create an argv wrapper that clears the child environment.

        The SDK's ``env=`` option overlays ``os.environ``; it does not replace
        it.  We therefore keep the parent process untouched and make the
        actual dsh exec receive an explicit whitelist via ``env -i``.
        """
        runtime_dir = self.config.resolved_runtime_dir
        runtime_dir.mkdir(parents=True, exist_ok=True)
        wrapper = runtime_dir / "dsh-clean-env"
        launch_args = _resolve_launch_args(self.config.dsh_bin)
        command = " ".join(shlex.quote(item) for item in launch_args)
        if self.lease is not None:
            command = shlex.join((sys.executable, "-I", "-S", str(Path(__file__).resolve().with_name("native_lifetime.py")), *launch_args))
        script = "\n".join(
            [
                "#!/bin/sh",
                "set -eu",
                "exec /usr/bin/env -i \\",
                '  "PATH=/usr/bin:/bin" \\',
                '  "LANG=C.UTF-8" \\',
                '  "NO_COLOR=1" \\',
                '  "PYTHONDONTWRITEBYTECODE=1" \\',
                '  "TMPDIR=${TMPDIR:?}" \\',
                '  "HOME=${TMPDIR:?}/home" \\',
                '  "XDG_CACHE_HOME=${TMPDIR:?}/cache" \\',
                '  "DSH_HOME=${DSH_HOME:?}" \\',
                '  "AIOPS_DSH_RUNTIME_EPOCH=${AIOPS_DSH_RUNTIME_EPOCH-}" \\',
                *([f'  "{key}=${{{key}:?}}" \\' for key in self.lease.env] if self.lease is not None else []),
                *(['  "AIOPS_MODEL_API_KEY=${AIOPS_MODEL_API_KEY-}" \\'] if self.config.native_openai else [
                    '  "DEEPSEEK_BASE_URL=${DEEPSEEK_BASE_URL-}" \\',
                    '  "DEEPSEEK_API_KEY=${DEEPSEEK_API_KEY-}" \\',
                ]),
                f"  {command} \"$@\"",
                "",
            ]
        )
        if not wrapper.exists() or wrapper.read_text() != script:
            wrapper.write_text(script)
            wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return wrapper


def _default_harness_factory(**kwargs: Any) -> Any:
    try:
        from deepseek_harness import DeepSeekHarness
    except ImportError as exc:
        raise DshRuntimeError("runtime_dependency_missing", "deepseek-harness-sdk is not installed") from exc
    return DeepSeekHarness(**kwargs)


def _default_history_bridge(runtime_dir: Path, sessions_root: Path, operations=None, *, web_access=None) -> _HistoryBridge:
    from .native_history import NativeHistoryBridge

    return NativeHistoryBridge(runtime_dir / "native-history", sessions_root=sessions_root,
                               operations=operations, web_access=web_access)


def _resolve_launch_args(dsh_bin: Path | None) -> tuple[str, ...]:
    if dsh_bin is not None:
        return (str(dsh_bin),)
    try:
        from deepseek_harness_runtime import resolve_bundled_launch_args
    except ImportError as exc:
        raise DshRuntimeError("runtime_dependency_missing", "deepseek-harness-runtime-bin is not installed") from exc
    return tuple(str(item) for item in resolve_bundled_launch_args())


def _absolute_path(value: Path | str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"runtime path must be absolute: {value!r}")
    return path.resolve()


def _require_id(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError(f"{field_name} must be a non-empty string of at most 200 characters")
    return value


def _require_content(value: str, *, maximum_bytes: int = 64 * 1024) -> None:
    if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > maximum_bytes:
        raise ValueError("composed native input must be non-empty and within its byte limit")


def _notification_data(notification: Any) -> JsonObject:
    method = getattr(notification, "method", None)
    payload = getattr(notification, "payload", None)
    return {"method": str(method), "params": copy.deepcopy(payload if isinstance(payload, Mapping) else {})}


def _project_turn(result: Any) -> DshTurnResult:
    events = tuple(copy.deepcopy(item) for item in getattr(result, "events", ()) if isinstance(item, Mapping))
    notifications = tuple(
        _notification_data(item) for item in getattr(result, "notifications", ())
    )
    return DshTurnResult(
        session_id=str(getattr(result, "session_id")),
        final_response=str(getattr(result, "final_response", "")),
        finish_reason=getattr(result, "finish_reason", None),
        events=events,
        notifications=notifications,
    )
