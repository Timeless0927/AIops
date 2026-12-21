from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys


def test_sigterm_stops_acceptance_drains_and_closes_without_sigkill():
    source = '''
from apps.aiops_dsh_runtime.lifecycle import RuntimeLifecycle
import os, signal, threading
events=[]
class Service:
    def start(self): events.append('start')
    def begin_shutdown(self): events.append('unready')
    def drain(self, seconds): events.append(('drain', seconds))
    def close(self): events.append('sdk-closed')
class Server:
    def __init__(self): self.stop=threading.Event()
    def serve_forever(self, **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)
        self.stop.wait(3)
    def shutdown(self):
        events.append('http-stopped')
        self.stop.set()
    def server_close(self): events.append('http-closed')
RuntimeLifecycle(Service(), Server(), drain_seconds=0.1).run()
assert events == ['start', 'unready', ('drain', 0.1), 'http-stopped', 'http-closed', 'sdk-closed'], events
print('bounded-sigterm-exit')
'''
    process = subprocess.run([sys.executable, '-c', source], cwd=Path(__file__).parents[1],
                             env={**os.environ, 'PYTHONPATH': '.'}, capture_output=True, text=True, timeout=5)
    assert process.returncode == 0, process.stderr
    assert process.stdout.strip() == 'bounded-sigterm-exit'


def test_start_failure_still_closes_service_and_restores_handlers():
    import pytest
    from apps.aiops_dsh_runtime.lifecycle import RuntimeLifecycle
    calls = []
    class Service:
        def start(self): raise RuntimeError('startup failed')
        def begin_shutdown(self): calls.append('unready')
        def drain(self, seconds): calls.append('drain')
        def close(self): calls.append('closed')
    class Server:
        def server_close(self): calls.append('http-closed')
    previous = signal.getsignal(signal.SIGTERM)
    with pytest.raises(RuntimeError, match='startup failed'):
        RuntimeLifecycle(Service(), Server()).run()
    assert calls == ['unready', 'drain', 'http-closed', 'closed']
    assert signal.getsignal(signal.SIGTERM) is previous


def test_cleanup_failure_restores_signals_and_runs_remaining_cleanup():
    from apps.aiops_dsh_runtime.lifecycle import RuntimeLifecycle
    calls = []
    class Service:
        def start(self): raise LookupError('startup')
        def begin_shutdown(self): raise RuntimeError('admission cleanup')
        def drain(self, seconds): calls.append('drain')
        def close(self): calls.append('close')
    class Server:
        def server_close(self): raise RuntimeError('socket cleanup')
    import pytest
    previous = signal.getsignal(signal.SIGTERM)
    lifecycle = RuntimeLifecycle(Service(), Server())
    with pytest.raises(LookupError, match='startup'):
        lifecycle.run()
    assert calls == ['drain', 'close']
    assert lifecycle.shutdown_failures == ['admission:RuntimeError', 'socket:RuntimeError']
    assert signal.getsignal(signal.SIGTERM) is previous


def test_stuck_server_shutdown_cannot_block_signal_restoration():
    import threading
    import time
    from apps.aiops_dsh_runtime.lifecycle import RuntimeLifecycle
    release, serving = threading.Event(), threading.Event()
    class Service:
        def start(self): pass
        def begin_shutdown(self): pass
        def drain(self, seconds): return True
        def close(self): pass
    class Server:
        def serve_forever(self, **kwargs):
            serving.set()
            release.wait(10)
        def shutdown(self): release.wait(10)
        def server_close(self): pass
    lifecycle = RuntimeLifecycle(Service(), Server(), drain_seconds=0, close_seconds=2.5)
    def stop():
        assert serving.wait(1)
        lifecycle.request_stop()
    stopper = threading.Thread(target=stop)
    stopper.start()
    previous = signal.getsignal(signal.SIGTERM)
    started = time.monotonic()
    try:
        assert lifecycle.run() == 1
        assert time.monotonic() - started < 3
        assert 'http:timeout' in lifecycle.shutdown_failures
        assert lifecycle.operations.snapshot()['running'] > 0
        assert signal.getsignal(signal.SIGTERM) is previous
    finally:
        release.set()
        from apps.aiops_dsh_runtime.lifecycle_budget import Deadline
        assert lifecycle.operations.settle(Deadline.after(1))
        lifecycle.operations.collect()
        stopper.join(1)
        lifecycle.http_worker.join(1)
