"""Accepted-request lifetime and HTTP dispatch within Parent Transport."""
from __future__ import annotations

from http.server import HTTPServer
import socket
from socketserver import BaseServer, TCPServer
import threading
import time

from .lifecycle_budget import Deadline


class ModelTransportError(RuntimeError):
    def __init__(self, code: str, status: int = 502) -> None:
        super().__init__(code)
        self.code, self.status = code, status


ModelTransportError.__module__ = 'apps.aiops_dsh_runtime.model_transport'


def _acquire(lock, deadline) -> bool:
    if deadline is None:
        return lock.acquire()
    return lock.acquire(timeout=max(0, deadline - time.monotonic()))


def _close(sock: socket.socket) -> None:
    errors = []
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    except BaseException as error:
        errors.append(error)
    try:
        sock.close()
    except BaseException as error:
        errors.append(error)
    if errors:
        raise BaseExceptionGroup('Socket cleanup failed', errors)


class _Call:
    def __init__(self, client: socket.socket, timeout: float, accepted_at: float, operations=None) -> None:
        self.operations = operations
        self.deadline = accepted_at + timeout
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.cleanup_lock = threading.Lock()
        self.result_lock = threading.Lock()
        self.report_done = threading.Event()
        self.report_done.set()
        self.report_budget = self.report_error = None
        self.report_state = 'unclaimed'
        self.observer = self.transport = self.worker = None
        self.admitted = self.reported = self.slot_owned = False
        self.result_reason = 'provider_unavailable'
        self.diagnostic = ('local', None, None)
        self.sockets = {client}
        self.errors = []
        self.timer = threading.Timer(max(0, self.deadline - time.monotonic()), self.abort)
        self.timer.daemon = True

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if self.cancelled.is_set() or left <= 0:
            raise ModelTransportError('timeout', 504)
        return left

    def add(self, sock: socket.socket) -> None:
        with self.lock:
            self.sockets.add(sock)
            if not self.cancelled.is_set():
                return
        # Ownership remains here even if a later close of this socket fails.
        raise ModelTransportError('model_transport_closed', 503)

    def abort(self, deadline=None, *, local_cancel=False) -> list:
        incomplete = ModelTransportError('model_transport_close_incomplete', 503)
        if not _acquire(self.cleanup_lock, deadline):
            return [incomplete]
        errors = []
        try:
            try:
                # Publish before exposing EOF. An already-running callback must
                # finish first; a timeout retains sockets for the next cleanup.
                self.report('timeout' if time.monotonic() >= self.deadline else 'provider_unavailable',
                            deadline, local_cancel=local_cancel)
            except BaseException as error:
                errors.append(error)
                return errors
            self.cancelled.set()
            self.timer.cancel()
            if not _acquire(self.lock, deadline):
                errors.append(incomplete)
                return errors
            try:
                sockets = tuple(self.sockets)
            finally:
                self.lock.release()
            for sock in sockets:
                try:
                    if self.operations is None:
                        _close(sock)
                    else:
                        operations = self.operations
                        with operations.scope(operations.cleanup_deadline(max(0, (deadline or self.deadline) - time.monotonic())), cleanup=True):
                            operations.call(sock, "socket-close", lambda sock=sock: _close(sock))
                except BaseException as error:
                    errors.append(error)
                else:
                    if _acquire(self.lock, deadline):
                        try:
                            self.sockets.discard(sock)
                        finally:
                            self.lock.release()
                    else:
                        errors.append(incomplete)
            return errors
        finally:
            self.errors = errors
            self.cleanup_lock.release()

    def admit(self, transport) -> None:
        with self.result_lock:
            self.remaining()
            transport._check_open()
            transport._result_started()
            self.transport = transport
            self.admitted = True
            self.observer = lambda reason: transport._result_finished(
                reason, diagnostic=self.diagnostic)

    def _report_window(self, deadline):
        operations = self.operations
        budget = operations.cleanup_deadline(2) if operations else Deadline.after(2)
        end = budget.expires_at
        if deadline is not None:  # Internal callers supply this Operations clock domain.
            end = min(end, deadline)
        turn = self.transport._execution_deadline if self.transport is not None else None
        if turn is not None:
            # Convert the root's remaining tail into the observation clock's
            # domain; never compare an injected clock's absolute value to T.
            now = budget.clock()
            end = min(end, now + max(0, turn.expires_at - turn.clock()))
        budget = Deadline(end, min(budget.work_until, end), budget.clock, budget.root)
        return budget.within(self.report_budget) if self.report_budget is not None else budget

    def _select_result(self, reason, budget, *, local_cancel):
        # Caller holds result_lock. Selection neither claims delivery nor does I/O.
        if self.admitted and not self.reported:
            if local_cancel:
                reason = 'timeout' if time.monotonic() >= self.deadline else 'local_cancelled'
            elif reason is None and time.monotonic() >= self.deadline:
                reason = 'timeout'
            if reason is None and (self.cancelled.is_set() or self.transport._closed.is_set()):
                reason = 'timeout' if time.monotonic() >= self.deadline else 'provider_unavailable'
            self.reported, self.result_reason = True, reason
            self.report_budget = budget
            self.report_done.clear()

    def classify_stop(self, budget):
        budget.check()
        if not self.result_lock.acquire(timeout=budget.remaining()):
            raise ModelTransportError('model_transport_close_incomplete', 503)
        try:
            budget.check()
            self._select_result('provider_unavailable', self._report_window(budget.work_until), local_cancel=True)
        finally:
            self.result_lock.release()

    def report(self, reason, deadline=None, *, local_cancel=False):
        budget = self._report_window(deadline)
        if not self.result_lock.acquire(timeout=budget.remaining()):
            raise ModelTransportError('model_transport_close_incomplete', 503)
        observer = None
        try:
            if self.report_budget is not None:
                budget = budget.within(self.report_budget)
            self._select_result(reason, budget, local_cancel=local_cancel)
            if self.admitted and self.report_state == 'unclaimed':
                self.report_state = 'claimed'
                observer = self.observer
        finally:
            self.result_lock.release()
        if observer is not None:
            def deliver():
                self.report_state = 'running'
                try:
                    observer(self.result_reason)
                finally:
                    self.report_state = 'exited'
                    self.report_done.set()
            try:
                operations = self.transport.operations
                with operations.scope(budget, cleanup=True):
                    operations.call(self, "result-observer", deliver)
            except BaseException as error:
                self.report_error = error
                if not self.report_done.is_set():
                    raise ModelTransportError("model_transport_close_incomplete", 503) from error
                # Returned callback errors do not change its actual exit observation.
        elif not self.report_done.wait(budget.remaining()):
            raise ModelTransportError('model_transport_close_incomplete', 503) from self.report_error
        return self.result_reason


class _Server(HTTPServer):
    allow_reuse_address = False

    def __init__(self, transport, handler) -> None:
        self.transport = transport
        self.slots = threading.BoundedSemaphore(4)
        BaseServer.__init__(self, ('127.0.0.1', 0), handler)
        self.socket = transport._socket_io.socket(self.address_family, self.socket_type)
        with transport._lock:
            transport._server = self
        try:
            transport._check_open()
            self.server_bind()
            transport._check_open()
            self.server_activate()
        except BaseException as error:
            try:
                self.server_close()
            except BaseException as cleanup:
                raise error from BaseExceptionGroup('Listener startup cleanup failed', [cleanup])
            raise
        self.timeout = 0.05

    def server_bind(self) -> None:
        TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = self.transport._socket_io.getfqdn(host)
        self.server_port = port

    def process_request(self, request, client_address) -> None:
        accepted_at = time.monotonic()
        transport = self.transport
        call = None
        request_attempted = False
        with transport._lock:
            transport._reap_workers()
            transport._calls[request] = None
        try:
            call = _Call(request, transport._timeout, accepted_at, transport.operations)
            with transport._lock:
                transport._calls[request] = call
            if transport._closed.is_set() or not self.slots.acquire(blocking=False):
                call.abort()
                return
            call.slot_owned = True

            def run() -> None:
                try:
                    if not transport._closed.is_set():
                        self.finish_request(request, client_address)
                except (OSError, ValueError):
                    pass
                except BaseException as error:
                    transport._fail(error)
                finally:
                    try:
                        call.abort()
                    finally:
                        self.slots.release()
                        call.slot_owned = False

            call.worker = threading.Thread(target=run, daemon=True, name='dsh-model-request')
            request.settimeout(call.remaining())
            call.timer.interval = call.remaining()
            if not transport._launch(call.timer):
                self.slots.release()
                call.slot_owned = False
                call.abort()
                return
            request_attempted = True
            if not transport._launch(call.worker):
                self.slots.release()
                call.slot_owned = False
                call.abort()
        except BaseException as error:
            transport._fail(error)
            if call is not None:
                try:
                    call.abort()
                finally:
                    if call.slot_owned and not request_attempted:
                        self.slots.release()
                        call.slot_owned = False
            # A failed start attempt might still run. Only its real target can
            # return that credit; an unstarted/unknown attempt stays retained.
