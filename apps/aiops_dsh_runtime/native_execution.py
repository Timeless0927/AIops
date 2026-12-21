"""Per-input SDK/transport ownership and exact parent response observations.

Lifecycle serialization, management and probe ownership stay with the runtime.
This module neither allocates admissions nor records durable input facts.
"""
from __future__ import annotations

import hashlib
import json
import threading
import uuid
from copy import deepcopy

from .sdk_adapter import DshRuntimeError
from .lifecycle_budget import Deadline


BUSINESS_WAIT_SECONDS = 900.0
STOP_REASONS = frozenset({'turn_budget_exhausted', 'step_budget_exhausted',
                          'budget_exhausted', 'session_budget_exhausted', 'grant_expired'})


class _Child:
    """Retain every acquired SDK/transport through cleanup and late completion."""

    def __init__(self, *, sdk_factory, transport_factory, operations, tool_proxy,
                 check_open, check_available, timer_factory=threading.Timer):
        self.operations = operations
        self._sdk_factory, self._transport_factory = sdk_factory, transport_factory
        self._tool_proxy = tool_proxy
        self._check_open, self._check_available = check_open, check_available
        self._sdk = self._transport = None
        self._timer_factory = timer_factory
        self._timer = self._execution_deadline = None
        self._stop_lock = threading.Lock()
        self._stop_reason = self._stop_error = None
        self._read_state = threading.Condition()
        self._readers, self._closing = 0, False
        self._web_closing = False
        self.web_generation = uuid.uuid4().hex
        self.invalidate()

    @property
    def active_model_revision(self):
        return self._active_revision

    @property
    def alive(self):
        return self._sdk_ready and self._sdk is not None and self._sdk.alive

    @property
    def has_sdk(self):
        return self._sdk is not None

    def invalidate(self):
        self._sdk_ready = False
        self._active_revision = None
        self._image_input_supported = False
        self._outcomes = None
        self._identity = None
        self._prompted = False
        self._observed_parent = None

    def start_history(self, prepare_config):
        if self._sdk is None:
            config = prepare_config()
            self._check_available()
            self.operations.call(self, "sdk-factory", lambda: self._sdk_factory(config),
                                 acquired=lambda value: setattr(self, "_sdk", value))
            self._check_available()
            self.operations.call(self._sdk, "start", self._sdk.start)
            self._check_available()
            self._sdk_ready = True

    def activate(self, revision, targets, prepare_config):
        outcomes = ParentOutcomes()
        self.operations.call(self, "transport-factory",
            lambda: self._transport_factory(revision, targets, on_result=outcomes.record),
            acquired=lambda value: setattr(self, "_transport", value))
        self._check_open()
        self.operations.call(self._transport, "start", self._transport.start)
        self._check_open()
        config = prepare_config(self._transport)
        self._check_open()
        self.operations.call(self, "sdk-factory", lambda: self._sdk_factory(config),
                             acquired=lambda value: setattr(self, "_sdk", value))
        self._check_open()
        self.operations.call(self._sdk, "start", self._sdk.start)
        self._check_open()
        if self._tool_proxy is not None:
            self.operations.call(self._tool_proxy, "attach", lambda: self._tool_proxy.attach(self._sdk.client))
        self._check_open()
        self._outcomes = outcomes
        self._sdk_ready = True
        self._image_input_supported = revision.image_input_supported
        self._active_revision = revision.revision

    def cleanup(self):
        """Attempt all owned resources; return errors and retain original handles.

        The caller supplies the existing cleanup deadline scope. An opaque close
        return is not a native exit/flush certificate.
        """
        # Routing is invalid immediately, before any potentially blocking cleanup.
        self._web_closing = True
        errors = []
        if self._timer is not None:
            self._timer.cancel()
            self._timer.join(self.operations.cleanup_deadline(20).remaining())
            if self._timer.is_alive():
                errors.append(DshRuntimeError('runtime_unavailable', 'Turn timer remains owned'))
        if self._stop_error is not None:
            errors.append(self._stop_error)
        with self._read_state:
            self._closing = True
            budget = self.operations.current_deadline() or self.operations.cleanup_deadline(20)
            if not self._read_state.wait_for(lambda: self._readers == 0, timeout=budget.remaining()):
                errors.append(DshRuntimeError("runtime_unavailable", "Execution readers remain owned"))
        resources = [(r, method) for r, method in ((self._tool_proxy, "detach"), (self._sdk, "close"),
                                                  (self._transport, "close")) if r is not None]
        for resource, method in resources:
            try:
                self.operations.call(resource, method, getattr(resource, method), wait=False)
            except BaseException as error:  # noqa: BLE001 - attempt every acquired resource
                errors.append(error)
        for resource, method in resources:
            try:
                if self.operations.call(resource, method, getattr(resource, method)) is False:
                    raise DshRuntimeError("runtime_unavailable", "Native resource cleanup is incomplete")
            except BaseException as error:  # noqa: BLE001 - retain failures for lifecycle owner
                errors.append(error)
        return errors

    def release(self):
        """Drop references only after the lifecycle owner accounts for cleanup."""
        self._sdk = self._transport = None

    def query(self, native_id, **kwargs):
        with self._read_state:
            if self._closing:
                from .native_history import NativeHistoryError
                raise NativeHistoryError("runtime_unavailable", "Execution reader is closing")
            self._readers += 1
        try:
            return self._sdk.query(native_id, **kwargs)
        finally:
            with self._read_state:
                self._readers -= 1
                self._read_state.notify_all()

    def dispatch(self, native_id, content, *, action, images=(), required_images=0, execution_deadline=None, request_id=None):
        if self._sdk is None or self._active_revision is None:
            raise DshRuntimeError("provider_not_ready", "No native model is active")
        if (images or required_images) and not self._image_input_supported:
            raise DshRuntimeError("image_input_unsupported", "Current model does not accept images")
        if self._identity is None or self._identity["native_id"] != native_id or self._prompted:
            raise DshRuntimeError("runtime_unavailable", "Execution cannot accept another input")
        self._prompted = True  # A lost ACK can never permit a second prompt.
        self._execution_deadline = execution_deadline or Deadline.after(920, reserve=20, clock=self.operations.clock)
        if self._tool_proxy is None:
            raise DshRuntimeError('runtime_unavailable', 'Business execution requires the stop bridge')
        self._tool_proxy.configure_turn(self._execution_deadline, self.request_stop, self._identity)
        self._transport.begin_turn(required_images, execution_deadline=self._execution_deadline)
        self._timer = self._timer_factory(max(0, self._execution_deadline.expires_at - 320
                                             - self._execution_deadline.clock()), self._budget_stop)
        self._timer.daemon = False
        self._timer.start()
        with self.operations.scope(self._execution_deadline):
            return self.operations.call(self._sdk, 'dispatch', lambda: self._sdk.dispatch(
                native_id, content, action=action, **({'images': images} if images else {}),
                **({'request_id': request_id} if request_id is not None else {})))

    def cancel(self, native_id, *, runtime_epoch, turn):
        with self._read_state:
            if self._closing or self._sdk is None or not self._sdk_ready:
                return {"cancelled": False, "reason": "idle"}
            self._readers += 1
        try:
            return self._sdk.cancel(native_id, runtime_epoch=runtime_epoch, turn=turn)
        finally:
            with self._read_state:
                self._readers -= 1
                self._read_state.notify_all()

    def _budget_stop(self):
        try:
            self.request_stop('turn_budget_exhausted')
        except Exception as error:
            self._stop_error = error

    def request_stop(self, reason):
        if reason not in STOP_REASONS:
            raise ValueError('Invalid execution stop reason')
        with self._stop_lock:
            if self._stop_reason is not None:
                return
            self._stop_reason = reason
        try:
            with self.operations.scope(self._execution_deadline.cleanup().limited_by(2), cleanup=True):
                errors = []
                classified = False
                try:
                    self._tool_proxy.close_admission()
                except BaseException as error:
                    errors.append(error)
                try:
                    self.operations.call(self._transport, 'classify-stop', self._transport.classify_stop)
                    classified = True
                except BaseException as error:
                    errors.append(error)
                # Parent observer convergence can block for the remainder of
                # the bounded control window. Launch it independently so the
                # per-E native cancel publication is still attempted.
                attempts = []
                actions = [(self._transport, "stop-turn", self._transport.stop_turn)]
                if classified:
                    actions.append((self._tool_proxy, "native-cancel", lambda: self._tool_proxy.request_stop(reason)))
                for owner, phase, operation in actions:
                    try:
                        self.operations.call(owner, phase, operation, wait=False)
                        attempts.append((owner, phase, operation))
                    except BaseException as error:  # noqa: BLE001 - still attempt the sibling owner
                        errors.append(error)
                for owner, phase, operation in attempts:
                    try:
                        self.operations.call(owner, phase, operation)
                    except BaseException as error:  # noqa: BLE001 - retain each owner failure
                        errors.append(error)
                if errors:
                    raise BaseExceptionGroup("Turn stop did not converge", errors)
        except BaseException as error:
            self._stop_error = error
            raise

    def image_delivery(self):
        return self._transport.image_delivery() if self._transport else None

    def wait(self, native_id):
        with self.operations.scope(self._execution_deadline):
            self.operations.call(self._sdk, 'wait', lambda: self._sdk.wait(
                native_id, timeout_seconds=BUSINESS_WAIT_SECONDS))
            if not self._transport.wait_for_results(timeout_seconds=min(2,
                    self.operations.current_deadline().remaining())):
                raise DshRuntimeError('runtime_unavailable', 'Parent barrier is incomplete')
        return self._outcomes.reason()

    def bind(self, identity):
        self._identity = deepcopy(identity)

    def parent_result(self, identity):
        if self._identity != identity or not self._prompted or self._transport is None:
            return None
        self._transport.seal_turn()
        if not self._transport.wait_for_results(timeout_seconds=0):
            return None
        result = {**self._outcomes.aggregate(), **self._transport.sealed_results()}
        if result['admitted'] == 0 and self._stop_reason is None:
            return None
        self._observed_parent = deepcopy(result)
        return {"identity": deepcopy(self._identity), **result} if result else None

    @property
    def quiesced(self):
        return (self._sdk is None or self._sdk.quiesced) and not self.operations.snapshot(self)["running"]


class NativeExecution:
    """Own the history Host and an identity-indexed set of independent input children."""

    def __init__(self, **dependencies):
        self._dependencies = dependencies
        self.operations = dependencies["operations"]
        self._history = None
        self._inputs = {}
        self._web_cold_generations = {}
        self._lock = threading.RLock()
        self._revision = self._targets = self._prepare_config = None

    def _child(self, *, history=False, proxy=None):
        dependencies = dict(self._dependencies)
        dependencies["tool_proxy"] = None if history else proxy
        return _Child(**dependencies)

    @property
    def active_model_revision(self):
        return self._revision.revision if self._revision is not None else None

    @property
    def alive(self):
        return self._history is not None and self._history.alive

    @property
    def has_sdk(self):
        return self._history is not None and self._history.has_sdk

    @property
    def has_inputs(self):
        with self._lock:
            return bool(self._inputs)

    def invalidate(self):
        self._revision = None
        with self._lock:
            children = [*self._inputs.values(), self._history]
        for child in children:
            if child is not None:
                child.invalidate()

    def start_history(self, prepare_config):
        if self._history is None:
            self._history = self._child(history=True)
        self._history.start_history(prepare_config)

    def activate(self, revision, targets, prepare_config, prepare_history):
        self.start_history(prepare_history)
        self._revision, self._targets, self._prepare_config = revision, targets, prepare_config

    def prepare_input(self, identity):
        with self._lock:
            if (self._revision is None or identity["native_id"] in self._inputs
                    or identity["model_revision"] != self.active_model_revision):
                raise DshRuntimeError("runtime_unavailable", "Execution is unavailable or already owned")
            child = self._child()
            child.bind(identity)
            self._inputs[identity["native_id"]] = child  # Retain before any opaque acquisition.
        proxy_factory = self._dependencies["tool_proxy"]
        if proxy_factory is not None:
            self.operations.call(child, "proxy-factory", lambda: proxy_factory(identity),
                                 acquired=lambda proxy: setattr(child, "_tool_proxy", proxy))
        child.activate(self._revision, self._targets,
            lambda transport: self._prepare_config(transport, identity, child._tool_proxy))

    def web_route(self, *, runtime_epoch, native_id=None, child_generation=None):
        """Index existing owners, including unavailable inputs; never cold-fallback."""
        from .web_routing import HostWebRoute, WebRouteError
        with self._lock:
            child = self._inputs.get(native_id) if native_id is not None else None
            is_input = child is not None
            child = child if is_input else self._history
            if child is None:
                raise WebRouteError(503, 'web_route_unavailable')
            identity = child._identity
            # Bind cold routes to this Host and exact shell/SID scope without
            # registering a Session. Retirement stamps prevent cold revival.
            generation = (identity['child_generation'] if is_input and identity else
                          hashlib.sha256(json.dumps([runtime_epoch, child.web_generation,
                              native_id, self._web_cold_generations.get(native_id)],
                              ensure_ascii=True, separators=(',', ':')).encode()).hexdigest())
            if (child_generation is not None and child_generation != generation
                    or is_input and (identity is None or identity['runtime_epoch'] != runtime_epoch)):
                raise WebRouteError(409, 'web_route_stale')
            if child._web_closing or not child.alive:
                raise WebRouteError(503, 'web_route_unavailable')
            endpoint = child._sdk.web_endpoint()
            return HostWebRoute(runtime_epoch, native_id, generation,
                                'input' if is_input else 'history', endpoint)

    def _owned(self, identity):
        with self._lock:
            child = self._inputs.get(identity["native_id"])
        if child is None or child._identity != identity:
            raise DshRuntimeError("runtime_unavailable", "Execution identity mismatch")
        return child

    def bind_input(self, identity, grant):
        proxy = self._owned(identity)._tool_proxy
        if proxy is not None:
            generation = proxy.bind(identity["native_id"], grant,
                input_operation_id=identity["operation_id"], child_generation=identity["child_generation"])
            proxy.confirm(generation)

    def stop_input(self, identity):
        child = self._owned(identity)
        child._web_closing = True  # Revoke observation, never release the execution owner.
        proxy = child._tool_proxy
        if proxy is not None:
            proxy.unbind()

    def stop_admission(self):
        with self._lock:
            children = tuple(self._inputs.values())
        errors = []
        for child in children:
            if child._tool_proxy is not None:
                try:
                    self.operations.call(child._tool_proxy, "clear", child._tool_proxy.clear, wait=False)
                except BaseException as error:  # noqa: BLE001 - revoke every owned execution
                    errors.append(error)
        for child in children:
            if child._tool_proxy is not None:
                try:
                    self.operations.call(child._tool_proxy, "clear", child._tool_proxy.clear)
                except BaseException as error:  # noqa: BLE001 - retain any incomplete revocation
                    errors.append(error)
        if errors:
            raise BaseExceptionGroup("Execution revocation failed", errors)

    def retire_input(self, identity):
        child = self._owned(identity)
        errors = child.cleanup()
        if errors:
            raise BaseExceptionGroup("Execution cleanup failed", errors)
        if child._prompted and (child._observed_parent is None
                or not child._transport.wait_for_results(timeout_seconds=0)
                or {**child._outcomes.aggregate(), **child._transport.sealed_results()} != child._observed_parent):
            raise DshRuntimeError("runtime_unavailable", "Parent observations changed during cleanup")
        if not child.quiesced:
            raise DshRuntimeError("runtime_unavailable", "Execution cleanup is unproved")
        child.release()
        with self._lock:
            # A cold connection from before this input must never become valid
            # again after a fast live->cold transition between carrier checks.
            self._web_cold_generations[identity['native_id']] = uuid.uuid4().hex
            del self._inputs[identity["native_id"]]
        return True

    def cleanup(self):
        with self._lock:
            children = [*self._inputs.values(), self._history]
        children = [child for child in children if child is not None]
        errors = []
        # Fan out all child cleanups under the caller's one absolute deadline.
        for child in children:
            try:
                self.operations.call(child, "execution-close", child.cleanup, wait=False)
            except BaseException as error:  # noqa: BLE001 - attempt every child
                errors.append(error)
        for child in children:
            try:
                errors.extend(self.operations.call(child, "execution-close", child.cleanup))
            except BaseException as error:  # noqa: BLE001 - unresolved child remains owned
                errors.append(error)
        return errors

    def release(self):
        with self._lock:
            self._inputs.clear()
            self._web_cold_generations.clear()
            self._history = None

    def query(self, native_id, **kwargs):
        with self._lock:
            child = self._inputs.get(native_id, self._history)
        return child.query(native_id, **kwargs)

    def dispatch(self, native_id, content, **kwargs):
        with self._lock:
            child = self._inputs.get(native_id)
        if child is None:
            raise DshRuntimeError("runtime_unavailable", "No input execution is prepared")
        return child.dispatch(native_id, content, **kwargs)

    def cancel(self, native_id, *, runtime_epoch, turn):
        with self._lock:
            child = self._inputs.get(native_id)
        if child is None:
            return {"cancelled": False, "reason": "idle"}
        return child.cancel(native_id, runtime_epoch=runtime_epoch, turn=turn)

    def image_delivery(self, identity):
        return self._owned(identity).image_delivery()

    def wait(self, native_id):
        with self._lock:
            child = self._inputs[native_id]
        return child.wait(native_id)

    def parent_result(self, identity):
        with self._lock:
            child = self._inputs.get(identity["native_id"])
        return child.parent_result(identity) if child is not None else None


class ParentOutcomes:
    """Trusted parent transport observations, scoped to one explicit native turn."""

    def __init__(self):
        self._lock = threading.Lock()
        self._values = []

    def record(self, reason):
        from aiops.contracts.dsh_model_provider import bounded_reason_code
        if reason is not None and reason != 'local_cancelled':
            reason = ("provider_rejected" if reason in {"model_redirect_rejected",
                "model_dns_scope_rejected", "model_target_not_allowed"} else bounded_reason_code(reason))
        with self._lock:
            self._values.append(reason)

    def reason(self):
        with self._lock:
            # A native terminal event alone does not prove a complete model stream.
            return next((reason for reason in self._values if reason is not None),
                        None if self._values else "provider_unavailable")

    def result(self):
        with self._lock:
            if not self._values:
                return None
            return {"reason": next((reason for reason in self._values if reason is not None), None)}

    def aggregate(self):
        # Every callback is for one admitted attempt and finishes before the
        # transport's pending=0 barrier. This count never uses diagnostics.
        with self._lock:
            return {"admitted": len(self._values), "settled": len(self._values), "pending": 0,
                    "failed": sum(reason is not None for reason in self._values),
                    'local_cancelled': self._values.count('local_cancelled'),
                    "reason_code": next((reason for reason in self._values
                                         if reason is not None and reason != 'local_cancelled'), None)}
