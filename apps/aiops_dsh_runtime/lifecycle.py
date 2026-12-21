"""Process control with bounded observation and retained cleanup attempts."""
from __future__ import annotations

import json
import signal
import sys
import threading

from .lifecycle_budget import Deadline, DeadlineExpired, LifecyclePolicy
from .lifecycle_operations import LifecycleOperations


class RuntimeLifecycle:
    def __init__(self, service, server, *, drain_seconds=15, close_seconds=20, operations=None):
        self.policy = LifecyclePolicy(drain_seconds=drain_seconds, close_seconds=close_seconds)
        if close_seconds <= 0:
            raise ValueError("close_seconds must be positive")
        self.service, self.server = service, server
        self.drain_seconds, self.close_seconds = drain_seconds, close_seconds
        self.operations = operations or LifecycleOperations()
        self._stop = threading.Event()
        self._shutdown = None
        self.shutdown_failures = []
        self._cleanup_owners = {name: object() for name in ("admission", "drain", "http", "socket", "sdk")}

    def request_stop(self, _signum=None, _frame=None):
        if self._shutdown is None:
            self._shutdown = Deadline.after(self.drain_seconds + self.close_seconds, clock=self.operations.clock)
        self.operations.stop()
        self._stop.set()

    def _observe(self, label, callback, deadline, *, launch=False):
        try:
            with self.operations.scope(deadline, cleanup=True):
                result = self.operations.call(self._cleanup_owners[label], label, callback, wait=not launch)
            if not launch and result is False:
                self.shutdown_failures.append(label + ":incomplete")
        except DeadlineExpired:
            self.shutdown_failures.append(label + ":timeout")
        except BaseException as error:
            self.shutdown_failures.append(label + ":" + type(error).__name__)

    def run(self):
        previous, worker = {}, None
        try:
            for sig in (signal.SIGTERM, signal.SIGINT):
                previous[sig] = signal.signal(sig, self.request_stop)
            if not self._stop.is_set():
                try:
                    with self.operations.scope(Deadline.after(30, clock=self.operations.clock)):
                        self.operations.call(self, "startup", self.service.start, stop_event=self._stop)
                except DeadlineExpired:
                    if not self._stop.is_set():
                        raise
            if not self._stop.is_set():
                worker = self._serve()
            while worker is not None and worker.is_alive() and not self._stop.wait(0.05):
                pass
        finally:
            self.request_stop()
            root = self._shutdown
            try:
                self._observe("admission", self.service.begin_shutdown, root.limited_by(1))
                drain = Deadline(root.expires_at, min(root.work_until, root.expires_at - self.close_seconds),
                                 root.clock, root.root)
                self._observe("drain", lambda: self.service.drain(drain.remaining()), drain)
                close = root.limited_by(self.close_seconds)
                callbacks = [("socket", self.server.server_close, close.limited_by(2)),
                             ("sdk", self.service.close, close)]
                if worker is not None:
                    callbacks.insert(0, ("http", self.server.shutdown, close.limited_by(2)))
                for label, callback, budget in callbacks:
                    self._observe(label, callback, budget, launch=True)
                for label, callback, budget in callbacks:
                    self._observe(label, callback, budget)
                if worker is not None:
                    worker.join(close.limited_by(.1).remaining())
                    if worker.is_alive():
                        self.shutdown_failures.append("http-worker:incomplete")
                if not self.operations.settle(close):
                    self.shutdown_failures.append("operations:incomplete")
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
                if self.shutdown_failures:
                    print(json.dumps({"event": "dsh_shutdown_incomplete", "failures": self.shutdown_failures}),
                          file=sys.stderr, flush=True)
        return 1 if self.shutdown_failures else 0

    def _serve(self):
        worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1},
                                  name="dsh-http", daemon=False)
        # The lifecycle retains this thread, even if shutdown returns incomplete.
        self.http_worker = worker
        worker.start()
        return worker
