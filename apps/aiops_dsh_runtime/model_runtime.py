"""Native model activation and isolated validation; configuration belongs to G."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import json
from functools import partial
from pathlib import Path
import tempfile
import threading
import time
import uuid

from aiops.contracts.dsh_model_provider import VerificationResult
from .sdk_adapter import DshRuntimeError, DshSdkAdapter
from .lifecycle_operations import LifecycleOperations
from .lifecycle_budget import DeadlineExpired
from .native_execution import NativeExecution, ParentOutcomes


class NativeModelRuntime:
    """Manage shared history/configuration and independent input executions."""

    def __init__(self, config, approved_targets, *, transport_factory=None, sdk_factory=None, tool_proxy_factory=None, operations=None, native_root=None, web_access=None):
        self.operations = operations or LifecycleOperations()
        if transport_factory is None:
            from .model_transport import ModelTransport
            transport_factory = partial(ModelTransport, operations=self.operations)
        self.config, self.targets = config, approved_targets
        self._transport_factory = transport_factory
        if sdk_factory is None and native_root is None:
            raise ValueError("The real Native runtime requires its assembly-owned root")
        self.native_root = native_root
        self._web_access = web_access
        self._default_sdk = sdk_factory is None
        self._sdk_factory = sdk_factory or partial(DshSdkAdapter, operations=self.operations)
        self._closed = threading.Event()
        self._failure = None
        self._switch = threading.RLock()
        self._query_state = threading.Condition()
        self._readers = 0
        self._switching = False
        self._tool_proxy_factory = tool_proxy_factory or self._control_proxy
        self._probe_sdk = self._probe_transport = self._probe_directory = None
        self._probe_root = None
        self._configuration_writing = False
        self._execution = NativeExecution(sdk_factory=self._make_sdk,
            transport_factory=self._transport_factory, operations=self.operations, tool_proxy=self._tool_proxy_factory,
            check_open=self._check_open, check_available=self._check_available)

    def _control_proxy(self, identity):
        from .tool_proxy import ToolProxy
        from .tool_gate import ToolCallGate
        return ToolProxy(ToolCallGate(request_id_factory=lambda: uuid.uuid4().hex), None,
            response_dir=self.config.resolved_runtime_dir / 'executions' / identity['child_generation'] / 'tool-responses',
            runtime_epoch=lambda: identity['runtime_epoch'], operations=self.operations)

    def _make_sdk(self, config):
        options = ({'web_access': self._web_access} if self._web_access is not None
                   and config.dsh_home == self.config.dsh_home and config.profile == 'aiops-web' else {})
        if not self._default_sdk:
            return self._sdk_factory(config, **options)
        root = self.native_root
        if config.dsh_home != self.config.dsh_home:
            from .native_lifetime import NativeRoot
            root = NativeRoot.acquire(config.dsh_home)
            self._probe_root = root
        lease = root.lease()
        try:
            return self._sdk_factory(config, lease=lease, **options)
        except BaseException:
            root.retire(lease, deadline=self.operations.cleanup_deadline(2))
            raise

    def _business_config(self, config, proxy):
        return (replace(config, extra_patches=(*config.extra_patches, self.operations.call(proxy, "patch", proxy.patch)))
                if proxy is not None else config)

    @property
    def active_model_revision(self):
        return self._execution.active_model_revision if not self._closed.is_set() and self._failure is None else None

    @property
    def alive(self):
        return (not self._closed.is_set() and self._failure is None
                and self._execution.alive)

    @property
    def tool_proxy_state(self):
        return "disabled" if self._tool_proxy_factory is None else ("alive" if self.alive else "stopped")

    def _check_open(self):
        self.operations.check()
        self._check_available()
        if self.operations.snapshot(self)["expired"]:
            raise DshRuntimeError("runtime_unavailable", "Local operations remain unresolved")
        if self._configuration_writing:
            raise DshRuntimeError("runtime_busy", "Configuration write owns the native lifecycle")

    def _check_available(self):
        self.operations.check()
        if self._closed.is_set():
            raise DshRuntimeError("runtime_closed", "Native runtime is closed")
        if self._failure is not None:
            raise DshRuntimeError("runtime_unavailable", "Native resource ownership is unresolved") from self._failure

    def _invalidate(self):
        self._execution.invalidate()

    def _fail(self, error):
        if self._failure is None:
            self._failure = error
        self._invalidate()

    def _cleanup_current(self):
        with self.operations.scope(self.operations.cleanup_deadline(20), cleanup=True):
            """Attempt every acquired component; None is only an API return, not exit.

            A failed instance retains even opaque handles for later close attempts.
            Input retirement separately requires the SDK lease and worker fence.
            """
            errors = self._execution.cleanup()
            errors.extend(self._cleanup_probe())
            return errors

    def _cleanup_probe(self):
        with self.operations.scope(self.operations.cleanup_deadline(20), cleanup=True):
            """Keep probe handles and working files until all cleanup calls return.

            Opaque success is the existing Adapter API, never native exit/fencing.
            A failed owner keeps the same handles even after a later retry returns.
            """
            errors = []
            resources = [r for r in (self._probe_sdk, self._probe_transport) if r is not None]
            for resource in resources:
                try:
                    self.operations.call(resource, "close", resource.close, wait=False)
                except BaseException as error:
                    errors.append(error)
            for resource in resources:
                try:
                    if self.operations.call(resource, "close", resource.close) is False:
                        raise DshRuntimeError("runtime_unavailable", "Probe cleanup is incomplete")
                except BaseException as error:
                    errors.append(error)
            if self._probe_root is not None and not self._probe_root.close():
                errors.append(DshRuntimeError("runtime_unavailable", "Probe native root remains owned"))
            if not errors and self._probe_directory is not None:
                try:
                    self.operations.call(self._probe_directory, "cleanup", self._probe_directory.cleanup)
                except BaseException as error:
                    errors.append(error)
            if not errors and self._failure is None:
                self._probe_sdk = self._probe_transport = self._probe_directory = None
                self._probe_root = None
            return errors

    def _fail_and_cleanup(self, error):
        self._fail(error)
        errors = [failure for failure in self._cleanup_current() if failure is not error]
        if errors:
            raise error from BaseExceptionGroup("Native resource cleanup failed", errors)
        raise error

    def _history_config(self):
        return replace(self.config, initialize_model=False, native_openai=False,
                       base_url=None, api_key=None)

    @contextmanager
    def _change_sdk(self):
        deadline = self.operations.deadline(10)
        if not self._switch.acquire(timeout=deadline.remaining()):
            raise DshRuntimeError("runtime_busy", "Native SDK lifecycle is busy")
        try:
            with self._query_state:
                previous = self._switching  # start() can reenter during recovery.
                if self._configuration_writing:
                    raise DshRuntimeError("runtime_busy", "Configuration write owns the native lifecycle")
                if previous and self._probe_transport is not None:
                    raise DshRuntimeError("runtime_busy", "A probe owns the native lifecycle")
                self._switching = True
                if not self._query_state.wait_for(lambda: self._readers == 0, timeout=deadline.remaining()):
                    self._switching = previous
                    raise DshRuntimeError("runtime_busy", "Native history reads have not finished")
            try:
                yield
            finally:
                with self._query_state:
                    self._switching = previous
        finally:
            self._switch.release()

    def start(self):
        with self.operations.scope(self.operations.deadline(30)):
            self._check_open()
            with self._change_sdk():
                self._check_open()
                self._start_history()

    def _start_history(self):
        # Called only by the lifecycle owner, including its guarded write preparation.
        try:
            self._execution.start_history(self._history_config)
        except BaseException as error:
            self._fail_and_cleanup(error)

    def _stop_current(self):
        self._invalidate()
        errors = self._cleanup_current()
        if errors:
            self._fail(errors[0])
            if len(errors) > 1:
                raise errors[0] from BaseExceptionGroup("Native resource cleanup failed", errors[1:])
            raise errors[0]
        if self._failure is None:
            # Normal explicit switches retain the existing Adapter API semantics.
            # This releases parent references, never a durable/native execution slot.
            self._execution.release()

    def activate(self, revision):
        with self.operations.scope(self.operations.deadline(60, reserve=20)):
            self._check_open()
            with self._change_sdk():
                self._check_open()
                self.targets.require_allowed(revision.endpoint, revision.endpoint_scope)
                if self._execution.has_inputs:
                    raise DshRuntimeError("runtime_busy", "Input executions own the revision")
                self._stop_current()
                try:
                    self._execution.activate(revision, self.targets,
                        lambda transport, identity, proxy: self._business_config(self._model_config(
                            replace(self.config, runtime_dir=self.config.resolved_runtime_dir / "executions" / identity["child_generation"],
                                    tmp_dir=self.config.resolved_runtime_dir / "executions" / identity["child_generation"] / "tmp",
                                    runtime_epoch=identity["runtime_epoch"]),
                            revision, transport), proxy), self._history_config)
                except BaseException as error:
                    self._fail_and_cleanup(error)

    def deactivate(self):
        with self.operations.scope(self.operations.deadline(60, reserve=20)):
            self._check_open()
            with self._change_sdk():
                self._check_open()
                if self._execution.has_inputs:
                    raise DshRuntimeError("runtime_busy", "Input executions own the revision")
                self._stop_current()
                self.start()

    def close(self, *, deadline=None):
        with self.operations.scope(deadline or self.operations.cleanup_deadline(20), cleanup=True):
            with self._query_state:
                # Orders the close request against the write permission below.
                # A permission already granted may commit; no new resource can start.
                self._closed.set()
            if self.native_root is not None:
                self.native_root.close()  # Shut new lease/launch admission before cleanup.
            # Close all existing E concurrently, even when another E still has
            # an opaque acquisition. Its handles and root stay owned on timeout.
            self._invalidate()
            errors = self._execution.cleanup()
            # Business E close fans out immediately. The global probe keeps its
            # original lifecycle owner through acquisition and its finally block.
            budget = self.operations.current_deadline()
            if not self._switch.acquire(timeout=budget.remaining()):
                errors.append(DeadlineExpired("Probe lifecycle remains owned"))
            else:
                try:
                    errors.extend(self._cleanup_probe())
                finally:
                    self._switch.release()
            if errors:
                self._fail(errors[0])
                raise errors[0]
            if self._failure is None:
                self._execution.release()
            if not self.operations.settle(self.operations.deadline(20)):
                raise DeadlineExpired("Local calls remain unresolved")
            if self.operations.snapshot()["pending"]:
                self._stop_current()
            self.operations.collect()
            if self.native_root is not None and not self.native_root.close():
                raise DshRuntimeError("runtime_unavailable", "Native root remains owned")

    @contextmanager
    def configuration_write_guard(self):
        with self.operations.scope(self.operations.deadline(60, reserve=20)):
            """Retire and prepare history before granting one local configuration write.

            The lifecycle mutex spans the commit, never the reader condition or
            Admission's state lock. Opaque SDK cleanup is not a native exit fence.
            """
            self._check_open()
            with self._change_sdk():
                self._check_open()
                with self._query_state:
                    self._configuration_writing = True
                try:
                    if self._execution.has_inputs:
                        raise DshRuntimeError("runtime_busy", "Input executions own the revision")
                    self._stop_current()
                    self._start_history()
                    with self._query_state:
                        # Permission linearizes here, after all fallible preparation.
                        # close may close native admission after this point; the
                        # already-permitted configuration commit precedes retirement.
                        self._check_available()
                    yield
                finally:
                    with self._query_state:
                        self._configuration_writing = False

    def query(self, native_id, **kwargs):
        with self.operations.scope(self.operations.deadline(10)):
            from .native_history import NativeHistoryError
            with self._query_state:
                self._check_open()
                if self._switching:
                    raise NativeHistoryError("runtime_unavailable", "Native SDK is switching")
                if not self._execution.has_sdk:
                    raise NativeHistoryError("runtime_unavailable", "Native history is unavailable")
                self._readers += 1
            try:
                # The real SDK/History owner bounds its own I/O and retains late subscriptions.
                return self._execution.query(native_id, **kwargs)
            finally:
                with self._query_state:
                    self._readers -= 1
                    self._query_state.notify_all()

    def dispatch(self, native_id, content, *, action, images=(), required_images=0, execution_deadline=None, request_id=None):
        self._check_open()
        return self._execution.dispatch(native_id, content, action=action,
            images=images, required_images=required_images, execution_deadline=execution_deadline,
            **({"request_id": request_id} if request_id is not None else {}))

    def cancel(self, native_id, *, runtime_epoch, turn):
        with self._input_access():
            return self._execution.cancel(native_id, runtime_epoch=runtime_epoch, turn=turn)

    def image_delivery(self, identity):
        self._check_open()
        return self._execution.image_delivery(identity)

    def wait(self, native_id):
        self._check_open()
        return self._execution.wait(native_id)

    @contextmanager
    def _input_access(self, *, cleanup=False):
        # Execution operations are readers of the configured revision. They may
        # overlap each other, but management/close must wait for these owners.
        with self._query_state:
            if not cleanup:
                self._check_open()
            if self._switching:
                raise DshRuntimeError("runtime_busy", "Native SDK is switching")
            self._readers += 1
        try:
            yield
        finally:
            with self._query_state:
                self._readers -= 1
                self._query_state.notify_all()

    def prepare_input(self, identity):
        with self.operations.scope(self.operations.deadline(60, reserve=20)), self._input_access():
            # Partial acquisition belongs only to this E. It remains indexed for
            # cleanup; one E failure must not retire the other class or its epoch.
            self._execution.prepare_input(identity)

    def web_route(self, *, runtime_epoch, native_id=None, child_generation=None):
        """Observe an existing Host without entering a reader or write window."""
        from .web_routing import WebRouteError
        if self._closed.is_set() or self._failure is not None or self._switching:
            raise WebRouteError(503, 'web_route_unavailable')
        return self._execution.web_route(runtime_epoch=runtime_epoch, native_id=native_id,
                                         child_generation=child_generation)

    def bind_input(self, identity, grant):
        with self._input_access():
            self._execution.bind_input(identity, grant)

    def stop_input(self, identity):
        return self._execution.stop_input(identity)

    def stop_admission(self):
        with self.operations.scope(self.operations.cleanup_deadline(1), cleanup=True):
            return self._execution.stop_admission()

    def parent_result(self, identity):
        self._check_open()
        return self._execution.parent_result(identity)

    def retire_input(self, identity):
        with self.operations.scope(self.operations.cleanup_deadline(20), cleanup=True), self._input_access(cleanup=True):
            return self._execution.retire_input(identity)

    @staticmethod
    def _model_config(base, revision, transport):
        # Only a random local channel marker reaches the child, never the real key.
        return replace(base, native_openai=True, initialize_model=True,
                       provider="aiops-managed-openai", model=revision.model,
                       base_url=transport.base_url, api_key=transport.marker,
                       image_input_supported=revision.image_input_supported,
                       context_window_tokens=revision.context_window_tokens,
                       max_output_tokens=revision.max_output_tokens,
                       request_timeout_seconds=revision.timeout_seconds)

    def probe(self, revision, nonce):
        with self.operations.scope(self.operations.deadline(180, reserve=20)):
            self._check_open()
            with self._change_sdk():
                self._check_open()
                if self._execution.has_inputs:
                    raise DshRuntimeError("runtime_busy", "Input executions exclude model probes")
                started = time.monotonic()
                self.targets.require_allowed(revision.endpoint, revision.endpoint_scope)
                probe_root = self.config.resolved_runtime_dir / "probes"
                self.operations.call(self, "probe-root", lambda: probe_root.mkdir(parents=True, exist_ok=True, mode=0o700))
                outcomes = ParentOutcomes()
                # Pure constructor rejection acquires no returned transport.
                self.operations.call(self, "probe-transport-factory",
                    lambda: self._transport_factory(revision, self.targets, on_result=outcomes.record),
                    acquired=lambda value: setattr(self, "_probe_transport", value))
                transport = self._probe_transport
                diagnostic = {'p': 'prepare', 'a': [None] * 5}
                failure = None
                try:
                    self._check_open()
                    self.operations.call(self, "probe-directory", lambda: tempfile.TemporaryDirectory(dir=probe_root),
                                         acquired=lambda value: setattr(self, "_probe_directory", value))
                    root = Path(self._probe_directory.name)
                    patch = root / "probe.patch.yml"
                    self.operations.call(self, "probe-patch", lambda: patch.write_text("- insert:\n    - id: aiops-readiness-probe\n      name: " +
                                     json.dumps(str(Path(__file__).with_name("readiness_probe.js"))) +
                                     "\n      config:\n        nonce: " + json.dumps(nonce) + "\n"))
                    diagnostic['p'] = 'transport_start'
                    self.operations.call(transport, "start", transport.start)
                    self._check_open()
                    base = replace(self.config, dsh_home=root / "home", workspace=root,
                                   profile="sdk-minimal",
                                   runtime_dir=root / "runtime", runtime_cwd=root, tmp_dir=root / "tmp",
                                   extra_patches=(Path(__file__).with_name("readonly.patch.yml"), patch))
                    diagnostic['p'] = 'sdk_construct'
                    self.operations.call(self, "probe-sdk-factory",
                        lambda: self._make_sdk(self._model_config(base, revision, transport)),
                        acquired=lambda value: setattr(self, "_probe_sdk", value))
                    sdk = self._probe_sdk
                    self._check_open()
                    diagnostic['p'] = 'sdk_start'
                    self.operations.call(sdk, "start", sdk.start)
                    self._check_open()
                    identifier = "model-probe-" + uuid.uuid4().hex
                    prompt = (
                        'This is an isolated model readiness task. Call readiness_probe exactly once '
                        'with the nonce from the JSON input below. After the tool succeeds, return '
                        'only the JSON object produced by that tool: the single key "nonce" with '
                        'its unchanged string value. Do not echo aiops_model_probe_v1, add extra keys, '
                        'use Markdown or code fences, or include any other text. Do not call other '
                        'tools or perform business actions.\n'
                        + json.dumps({"aiops_model_probe_v1": True, "nonce": nonce})
                    )
                    if revision.image_input_supported:
                        # Fixed small PNG; an explicit provider test owns this model action.
                        image = {"type": "image", "mimeType": "image/png", "data":
                            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="}
                        transport.begin_turn(1)
                        diagnostic['p'] = 'dispatch'
                        self.operations.call(sdk, "dispatch", lambda: sdk.dispatch(identifier, prompt, action="start", images=[image]))
                        self._check_open()
                        diagnostic['p'] = 'native_wait'
                        self.operations.call(sdk, "wait", lambda: sdk.wait(identifier))
                        self._check_open()
                        diagnostic['p'] = 'native_query'
                        view = self.operations.call(sdk, "query", lambda: sdk.query(identifier))
                        self._check_open()
                        page = self.operations.call(sdk, "history", lambda: sdk.query(identifier, kind="history", limit=100))
                        self._check_open()
                        diagnostic['f'] = _probe_finish(view, image=True)
                        diagnostic['p'] = 'image_tools'
                        calls = [e for e in page["events"] if e["type"] == "tool_call"]
                        completions = [e for e in page["events"] if e["type"] == "tool_result"]
                        _probe_tools(diagnostic, calls, completions, image=True)
                        if (view["execution"] != "completed" or len(calls) != 1 or len(completions) != 1
                                or calls[0]["display"].get("tool_name") != "readiness_probe"
                                or completions[0]["display"]["summary"] != "Native tool completed"):
                            raise ValueError("Image probe did not prove native tool completion")
                        diagnostic['p'] = 'json'
                        content = view["result"]["text"]
                        diagnostic['j'] = False
                        answer = json.loads(content)
                        diagnostic['a'] = _probe_shape(answer, nonce)
                    else:
                        diagnostic['p'] = 'submit'
                        result = self.operations.call(sdk, "submit", lambda: sdk.submit(identifier, prompt))
                        self._check_open()
                        diagnostic['f'] = _probe_finish(result)
                        diagnostic['p'] = 'json'
                        content = result.final_response
                        diagnostic['j'] = False
                        answer = json.loads(content)
                        diagnostic['a'] = _probe_shape(answer, nonce)
                        diagnostic['j'], diagnostic['p'] = True, 'tools'
                        calls = [e for e in result.events if e.get("type") == "tool/call"]
                        completions = [e for e in result.events if e.get("type") == "tool/result"]
                        _probe_tools(diagnostic, calls, completions)
                        if (len(calls) != 1 or len(completions) != 1
                                or calls[0].get("data", {}).get("name") != "readiness_probe"
                                or completions[0].get("data", {}).get("isError") is True):
                            raise ValueError("Probe did not prove native tool completion")
                    diagnostic['j'], diagnostic['p'] = True, 'barrier'
                    diagnostic['b'] = transport.wait_for_results(timeout_seconds=2)
                    self._check_open()
                    if not diagnostic['b']:
                        return VerificationResult.failed("provider_unavailable",
                            provider_summary=_probe_summary(diagnostic, transport))
                    reason = outcomes.reason()
                    if reason is not None:
                        diagnostic['p'] = 'parent'
                        return VerificationResult.failed(reason, latency_ms=int((time.monotonic()-started)*1000),
                            provider_summary=_probe_summary(diagnostic, transport))
                    diagnostic['n'] = answer == {"nonce": nonce}
                    diagnostic['p'] = 'image_delivery' if diagnostic['n'] and revision.image_input_supported else 'nonce'
                    if (answer != {"nonce": nonce} or revision.image_input_supported
                            and transport.image_delivery() != {"state": "complete", "error_code": None}):
                        raise ValueError("Probe did not prove native tool and nonce JSON")
                except Exception as error:
                    failure = error
                    self._check_open()
                    diagnostic['e'] = next((code for cls, code in (
                        (json.JSONDecodeError, 'json'), (ValueError, 'value'), (TypeError, 'type'),
                        (KeyError, 'key'), (OSError, 'io'), (RuntimeError, 'runtime'),
                    ) if isinstance(error, cls)), None)
                    diagnostic['b'] = transport.wait_for_results(timeout_seconds=2)
                    return VerificationResult.failed(outcomes.reason() or "invalid_response",
                        latency_ms=int((time.monotonic()-started)*1000),
                        provider_summary=_probe_summary(diagnostic, transport))
                except BaseException as error:
                    failure = error
                    raise
                finally:
                    errors = self._cleanup_probe()
                    if errors:
                        self._fail(errors[0])
                        causes = []
                        for error in (failure, *errors):
                            if error is not None and all(error is not cause for cause in causes):
                                causes.append(error)
                        # A fresh error avoids making a retained cleanup exception
                        # the cause of an earlier startup error which already cites it.
                        raise DshRuntimeError("runtime_unavailable", "Probe resource cleanup failed") from BaseExceptionGroup(
                            "Probe cleanup failed", causes)
                    self._check_open()
                return VerificationResult.succeeded(latency_ms=int((time.monotonic()-started)*1000),
                                                    provider_summary="native_tool_use_and_nonce_json_verified",
                                                    image_input_supported=revision.image_input_supported)


def _probe_finish(source, *, image=False):
    try:
        value = source.get('execution') if image else getattr(source, 'finish_reason', None)
        return value if type(value) is str and value in {
            'completed', 'complete', 'stop', 'length', 'tool_calls', 'cancelled', 'error',
        } else None
    except Exception:
        return None


def _probe_shape(answer, nonce):
    """Fixed boolean evidence only; never substitute for whole-object equality."""
    try:
        if type(answer) is not dict:
            return [False, None, None, None, None]
        present = 'nonce' in answer
        string = type(answer['nonce']) is str if present else None
        return [True, present, present and len(answer) == 1, string,
                answer['nonce'] == nonce if string else None]
    except Exception:
        return [None] * 5


def _probe_tools(diagnostic, calls, results, *, image=False):
    # The original validation owns rejection and short-circuit order. This
    # projection must tolerate malformed content that validation has not read.
    try:
        diagnostic.update(c=min(len(calls), 999), r=min(len(results), 999))
        if len(calls) != 1:
            diagnostic['t'] = False
        else:
            data = calls[0].get('display' if image else 'data')
            name = data.get('tool_name' if image else 'name') if type(data) is dict else None
            diagnostic['t'] = name == 'readiness_probe' if type(name) is str else None
        data = results[0].get('data') if not image and len(results) == 1 else None
        diagnostic['x'] = data.get('isError') if type(data) is dict else None
    except Exception:
        pass


def _probe_summary(diagnostic, transport):
    """Fit safe phase evidence in the existing 200-character verification result.

    The owner associates this field with its operation/revision. Omitted fields
    mean unobserved; a is object/key-present/only-key/string/field-equal, with
    null for unobserved or inapplicable. h is phase/status/code/result counts.
    Counts saturate at 999. This never emits native content or exception text.
    """
    enums = {
        'p': {'prepare', 'transport_start', 'sdk_construct', 'sdk_start', 'dispatch',
              'native_wait', 'native_query', 'image_tools', 'submit', 'json', 'tools',
              'barrier', 'parent', 'nonce', 'image_delivery', 'sdk_close', 'probe_cleanup'},
        'e': {'json', 'value', 'type', 'key', 'io', 'runtime'},
        'f': {'completed', 'complete', 'stop', 'length', 'tool_calls', 'cancelled', 'error'},
    }
    value = {k: diagnostic[k] for k, allowed in enums.items()
             if type(diagnostic.get(k)) is str and diagnostic[k] in allowed}
    value.update((k, diagnostic[k]) for k in ('c', 'r') if type(diagnostic.get(k)) is int
                 and 0 <= diagnostic[k] <= 999)
    value.update((k, diagnostic[k]) for k in ('t', 'x', 'j', 'n', 'b') if type(diagnostic.get(k)) is bool)
    shape = diagnostic.get('a')
    value['a'] = list(shape) if type(shape) is list and len(shape) == 5 and all(
        part is None or type(part) is bool for part in shape) else [None] * 5
    try:
        parent = transport.diagnostics()
        phases = {'local', 'target', 'dns', 'tcp', 'connect', 'tls', 'http_send',
                  'http_status', 'headers', 'body', 'complete'}
        codes = {'ok', 'response_headers', 'response_limit', 'response_incomplete',
                 'authentication_failed', 'rate_limited', 'timeout', 'provider_unavailable',
                 'provider_rejected', 'invalid_response'}
        phase, status, code = (parent.get(k) for k in ('phase', 'status', 'code'))
        value['h'] = [phase if type(phase) is str and phase in phases else None,
                      status if type(status) is int and 100 <= status <= 599 else None,
                      code if type(code) is str and code in codes else None,
                      *(parent[k] if type(parent.get(k)) is int and 0 <= parent[k] <= 999 else None
                        for k in ('admitted', 'finished', 'complete'))]
    except Exception:
        value['h'] = None  # A diagnostic failure cannot change the probe verdict.
    encoded = json.dumps(value, separators=(',', ':'))
    # Bounded critical fields fit in 200 characters including five false values
    # and the longest allowed phase/code/counts. Never truncate JSON or shape.
    if len(encoded) > 200:
        encoded = json.dumps({k: value[k] for k in ('p', 'j', 'n', 'b', 'h', 'a') if k in value},
                             separators=(',', ':'))
    return encoded
