"""Retain synchronous I/O attempts after bounded observation has expired.

This owner bounds waiting, not the underlying Python/OS operation. Each late
resource is delivered to its acquiring owner before its attempt can finish.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import threading
import time

from .lifecycle_budget import Deadline, DeadlineExpired


@dataclass
class _Attempt:
    owner: object
    phase: str
    thread: object = None
    done: threading.Event = field(default_factory=threading.Event)
    attempted: threading.Event = field(default_factory=threading.Event)
    result: object = None
    error: BaseException | None = None
    expired: bool = False


class LifecycleOperations:
    """One bounded set of calls, explicitly shared by a runtime's real adapters."""

    def __init__(self, *, clock=time.monotonic, start_thread=None, capacity=128):
        if type(capacity) is not int or capacity <= 0:
            raise ValueError("Invalid operation capacity")
        self.clock, self.capacity = clock, capacity
        self._start = start_thread or (lambda thread: thread.start())
        self._lock = threading.Lock()
        self._attempts = {}
        self._budget = ContextVar("runtime-local-budget", default=None)
        self._lineage = ContextVar("runtime-local-calls", default=())
        self._cleaning = ContextVar("runtime-local-cleanup", default=False)
        self._stopping = threading.Event()

    def current_deadline(self):
        """Return the effective scoped deadline without changing its bounds."""
        return self._budget.get()

    def deadline(self, seconds, *, reserve=0):
        parent = self._budget.get()
        return (parent.limited_by(seconds) if parent is not None else
                Deadline.after(seconds, reserve=reserve, clock=self.clock))

    def cleanup_deadline(self, seconds):
        parent = self._budget.get()
        return (parent.cleanup().limited_by(seconds) if parent is not None else
                Deadline.after(seconds, clock=self.clock))

    def stop(self):
        """Close the local effect gate; existing attempts and handles stay owned."""
        self._stopping.set()

    def check(self):
        if self._stopping.is_set() and not self._cleaning.get():
            raise DeadlineExpired("Runtime is stopping; new effects are refused")
        deadline = self._budget.get()
        if deadline is not None:
            deadline.check()

    @contextmanager
    def scope(self, deadline, *, cleanup=False):
        parent = self._budget.get()
        if parent is not None:
            # Cleanup may use the reserved tail, but never extend the root.
            deadline = deadline.within(parent.cleanup() if cleanup else parent)
        token = self._budget.set(deadline)
        cleaning = self._cleaning.set(cleanup or self._cleaning.get())
        try:
            yield deadline
        finally:
            self._cleaning.reset(cleaning)
            self._budget.reset(token)

    def call(self, owner, phase, operation, *, acquired=None, wait=True, stop_event=None):
        deadline = self._budget.get()
        if deadline is None:
            raise RuntimeError("External operations require an explicit deadline scope")
        cleaning = self._cleaning.get()
        key = (id(owner), phase)
        ancestors = self._lineage.get()
        if key in ancestors:
            raise RuntimeError("A lifecycle operation cannot reenter itself")
        if wait:
            with self._lock:
                prior = tuple(other for other_key, other in self._attempts.items()
                              if other.owner is owner and other_key != key and other_key not in ancestors)
            # Observe earlier phases without holding the registry lock. Cleanup
            # cannot race an opaque start, but an explicit retry may join it.
            for other in prior:
                if not other.attempted.wait(deadline.remaining()):
                    raise DeadlineExpired("Resource operation launch remains unresolved")
                if other.thread.ident is None or other.thread is threading.current_thread():
                    raise DeadlineExpired("Resource operation cannot be joined")
                other.thread.join(deadline.remaining())
                if other.thread.is_alive():
                    raise DeadlineExpired("Resource operation remains running")
        with self._lock:
            attempt = self._attempts.get(key)
            if attempt is None:
                self.check()
                if any(other.owner is owner and other_key not in ancestors
                       and (not other.attempted.is_set() or other.thread.is_alive())
                       for other_key, other in self._attempts.items()):
                    raise DeadlineExpired("The same resource still owns another operation")
                if len(self._attempts) >= self.capacity:
                    raise DeadlineExpired("Local operation capacity is unresolved")
                attempt = _Attempt(owner, phase)
                self._attempts[key] = attempt

                def invoke():
                    lineage = self._lineage.set((*ancestors, key))
                    try:
                        with self.scope(deadline, cleanup=cleaning):
                            self.check()
                            attempt.result = operation()
                            if acquired is not None:
                                acquired(attempt.result)
                    except BaseException as error:
                        attempt.error = error
                    finally:
                        attempt.done.set()
                        self._lineage.reset(lineage)

                attempt.thread = threading.Thread(target=invoke, name="dsh-owned-" + phase, daemon=False)
                launch = True
            else:
                launch = False
        if launch:
            try:
                self._start(attempt.thread)
            except BaseException:
                # A launcher may raise after Thread.start had its effect.
                if attempt.thread.ident is None:
                    with self._lock:
                        self._attempts.pop(key, None)
                raise
            finally:
                attempt.attempted.set()
        if not wait:
            return attempt
        if not attempt.attempted.wait(deadline.remaining()):
            attempt.expired = True
            raise DeadlineExpired("Local operation launch remains unresolved")
        while attempt.thread.is_alive() and deadline.remaining() > 0:
            if stop_event is not None and stop_event.is_set():
                break
            attempt.thread.join(min(0.05, deadline.remaining()))
        if attempt.thread.is_alive():
            attempt.expired = True
            raise DeadlineExpired("Local operation remains running")
        with self._lock:
            if self._attempts.get(key) is attempt:
                del self._attempts[key]
        if attempt.error is not None:
            raise attempt.error
        return attempt.result

    def settle(self, deadline):
        """Join the original attempts; never infer that returned handles closed."""
        ancestors = self._lineage.get()
        with self._lock:
            attempts = tuple((key, value) for key, value in self._attempts.items() if key not in ancestors)
        complete = True
        for _, attempt in attempts:
            if not attempt.attempted.wait(deadline.remaining()):
                complete = False
                continue
            if attempt.thread.ident is None or attempt.thread is threading.current_thread():
                complete = False
                continue
            attempt.thread.join(deadline.remaining())
            complete &= not attempt.thread.is_alive()
        return complete

    def close(self, deadline):
        return self.settle(deadline)

    def collect(self, owner=None):
        """Only cleanup owners call this after accounting for all late handles."""
        ancestors = self._lineage.get()
        with self._lock:
            for key, attempt in tuple(self._attempts.items()):
                if key not in ancestors and (owner is None or attempt.owner is owner) and attempt.attempted.is_set() and attempt.thread.ident is not None:
                    attempt.thread.join(0)
                    if not attempt.thread.is_alive():
                        del self._attempts[key]

    def snapshot(self, owner=None):
        ancestors = self._lineage.get()
        with self._lock:
            attempts = tuple(a for key, a in self._attempts.items() if key not in ancestors and (owner is None or a.owner is owner))
        return {"pending": len(attempts), "running": sum(a.thread.is_alive() for a in attempts),
                "expired": sum(a.expired for a in attempts), "native_exit": "unknown"}
