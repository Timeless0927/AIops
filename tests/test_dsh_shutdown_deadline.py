"""Real closed-state owner tree; external server and harness faults only."""
import signal
import threading
import time
from contextlib import suppress

from apps.aiops_dsh_runtime.lifecycle import RuntimeLifecycle
from apps.aiops_dsh_runtime.lifecycle_budget import Deadline
from test_dsh_management_deadline import ManagementRig


class ServerIO:
    def __init__(self):
        self.release = threading.Event()
        self.shutdown_entered = threading.Event()
        self.close_entered = threading.Event()
        self.block = False
        self.calls = []

    def serve_forever(self, **kwargs):
        self.release.wait()

    def shutdown(self):
        self.calls.append('http')
        self.shutdown_entered.set()
        if self.block:
            self.release.wait()
        self.release.set()

    def server_close(self):
        self.calls.append('socket')
        self.close_entered.set()


def retry(rig, server):
    server.release.set()
    # Release only the external fault, then let production observe its original attempts.
    for _ in range(3):
        with suppress(BaseException):
            with rig.operations.scope(Deadline.after(2), cleanup=True):
                rig.service.close()
        if rig.operations.settle(Deadline.after(1)):
            rig.operations.collect()
            break
    rig.close()
    assert rig.operations.snapshot()['pending'] == 0


def test_shutdown_and_all_cleanup_share_one_root_deadline(tmp_path):
    rig, server = ManagementRig(tmp_path), ServerIO()
    entered, release = threading.Event(), threading.Event()
    def close():
        entered.set()
        release.wait()
    rig.cleanup_hook = close
    lifecycle = RuntimeLifecycle(rig.service, server, drain_seconds=.04, close_seconds=.08, operations=rig.operations)
    previous = signal.getsignal(signal.SIGTERM)
    lifecycle.request_stop()
    started = time.monotonic()
    try:
        assert lifecycle.run() == 1
        assert .06 <= time.monotonic() - started < .7
        assert entered.is_set() and server.close_entered.is_set()
        assert rig.operations.snapshot()['running'] > 0
        assert rig.request()[0] >= 400
        assert signal.getsignal(signal.SIGTERM) is previous
        assert any('timeout' in x or 'incomplete' in x for x in lifecycle.shutdown_failures)
    finally:
        release.set()
        retry(rig, server)


def test_blocked_sync_seams_return_incomplete_without_claiming_exit(tmp_path):
    rig, server = ManagementRig(tmp_path), ServerIO()
    server.block = True
    lifecycle = RuntimeLifecycle(rig.service, server, drain_seconds=.02, close_seconds=.08, operations=rig.operations)
    # Start an external serve worker, then request stop from an actual Thread.
    stopper = threading.Thread(target=lambda: (time.sleep(.02), lifecycle.request_stop()))
    stopper.start()
    try:
        assert lifecycle.run() == 1
        assert server.shutdown_entered.is_set() and server.close_entered.is_set()
        assert rig.operations.snapshot()['native_exit'] == 'unknown'
        assert rig.operations.snapshot()['running'] > 0
        assert 'http:timeout' in lifecycle.shutdown_failures
    finally:
        server.release.set()
        retry(rig, server)
        stopper.join(1)
        lifecycle.http_worker.join(1)
        assert not stopper.is_alive() and not lifecycle.http_worker.is_alive()


def test_first_stop_deadline_survives_repeated_signal_and_start_block(tmp_path):
    entered, release = threading.Event(), threading.Event()
    def start():
        entered.set()
        release.wait()
    rig, server = ManagementRig(tmp_path, autostart=False, start_hook=start), ServerIO()
    lifecycle = RuntimeLifecycle(rig.service, server, drain_seconds=.03, close_seconds=.07, operations=rig.operations)
    def stop():
        assert entered.wait(1)
        lifecycle.request_stop()
        time.sleep(.02)
        lifecycle.request_stop()
    stopper = threading.Thread(target=stop)
    stopper.start()
    started = time.monotonic()
    try:
        assert lifecycle.run() == 1
        assert entered.is_set() and time.monotonic() - started < .8
        assert rig.operations.snapshot()['running'] > 0
        assert rig.runs == 0
    finally:
        release.set()
        retry(rig, server)
        stopper.join(1)
        assert not stopper.is_alive()


def test_subscription_close_is_retained_until_public_detach_retry(tmp_path):
    import pytest
    from apps.aiops_dsh_runtime.lifecycle_budget import DeadlineExpired
    from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations
    from apps.aiops_dsh_runtime.tool_gate import ToolCallGate
    from apps.aiops_dsh_runtime.tool_proxy import ToolProxy
    operations = LifecycleOperations()
    release, entered = threading.Event(), threading.Event()
    calls = []
    class Subscription:
        def drain(self, callback): pass
        def close(self):
            calls.append('close')
            entered.set()
            release.wait()
    subscription = Subscription()
    class Client:
        def subscribe_notifications(self, matches): return subscription
    proxy = ToolProxy(ToolCallGate(request_id_factory=lambda: 'owned'), object(),
        response_dir=tmp_path/'responses', runtime_epoch=lambda: 'epoch', operations=operations)
    proxy.attach(Client())
    try:
        for _ in range(2):
            with operations.scope(Deadline.after(.03)):
                with pytest.raises(DeadlineExpired):
                    proxy.detach()
        assert entered.is_set() and calls == ['close'] and proxy.state == 'stopped'
        with pytest.raises(RuntimeError):
            proxy.attach(Client())
        release.set()
        with operations.scope(Deadline.after(1)):
            proxy.detach()
        assert calls == ['close'] and operations.snapshot()['pending'] == 0
    finally:
        release.set()
        with operations.scope(Deadline.after(1)):
            proxy.detach()
        operations.collect()


def test_late_history_subscription_stays_owned_until_public_close(tmp_path):
    import pytest
    from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations
    from apps.aiops_dsh_runtime.native_history import NativeHistoryBridge, NativeHistoryError
    operations = LifecycleOperations()
    entered, release = threading.Event(), threading.Event()
    calls = []
    class Subscription:
        def drain(self, callback): pass
        def close(self): calls.append('close')
    class Client:
        def subscribe_notifications(self, matches):
            calls.append('subscribe')
            entered.set()
            release.wait()
            return Subscription()
    bridge = NativeHistoryBridge(tmp_path/'history', operations=operations)
    bridge.prepare()
    try:
        with pytest.raises(NativeHistoryError):
            bridge.query(Client(), 'native', timeout_seconds=.03)
        assert entered.is_set() and calls == ['subscribe']
        for _ in range(2):
            with operations.scope(Deadline.after(.03)):
                with pytest.raises(TimeoutError):
                    bridge.close()
        release.set()
        complete = False
        for _ in range(3):
            try:
                with operations.scope(Deadline.after(1)):
                    bridge.close()
                complete = True
                break
            except TimeoutError:
                pass
        assert complete and calls == ['subscribe', 'close']
    finally:
        release.set()
        operations.settle(Deadline.after(1))
        with operations.scope(Deadline.after(1)):
            bridge.close()
        operations.collect()


def test_stop_before_late_factory_return_never_starts_harness(tmp_path):
    entered, release = threading.Event(), threading.Event()
    rig = ManagementRig(tmp_path, autostart=False)
    server = ServerIO()
    def factory():
        entered.set()
        release.wait()
    rig.factory_hook = factory
    starts = []
    rig.start_hook = lambda: starts.append("start")
    lifecycle = RuntimeLifecycle(rig.service, server, drain_seconds=.02, close_seconds=.06,
                                 operations=rig.operations)
    def stop():
        assert entered.wait(1)
        lifecycle.request_stop()
    stopper = threading.Thread(target=stop)
    stopper.start()
    try:
        assert lifecycle.run() == 1
        assert rig.harnesses == [] and rig.operations.snapshot()['running'] > 0
        release.set()
        retry(rig, server)
        assert len(rig.harnesses) == 1 and rig.harnesses[0].closes > 0
        assert starts == [], 'PUBLIC_LATE_START_AFTER_STOP'
        assert rig.runs == 0 and len(rig.sdks) == 1
    finally:
        release.set()
        retry(rig, server)
        stopper.join(1)
        assert not stopper.is_alive()


def test_callback_calls_keep_distinct_request_owners_after_timeout():
    import json
    import pytest
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from apps.aiops_dsh_runtime.gateway_tool_callback import GatewayToolCallback
    from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations
    from apps.aiops_dsh_runtime.tool_gate import Admission
    operations = LifecycleOperations()
    release = threading.Event()
    requests = []
    class Opener:
        def open(self, request, **kwargs):
            requests.append(json.loads(request.data)['request_id'])
            release.wait()
            raise OSError('external callback failure')
    callback = GatewayToolCallback('https://owned.invalid', 'owned',
        Ed25519PrivateKey.from_private_bytes(b'k'*32), ca_file='external-opener-no-file',
        clock=lambda: 1700000000, nonce=lambda: 'n'*32, timeout=.03,
        opener=Opener(), operations=operations)
    try:
        for identifier in ('1'*32, '2'*32):
            admission = Admission('a'*32, dict(capability='A'*43, native_id='native',
                input_operation_id='input', request_id=identifier, tool_call_id=identifier,
                tool='k8s_deployment_status', tool_version=1, arguments={}))
            with pytest.raises(TimeoutError):
                callback.call(admission, runtime_epoch='epoch')
        assert requests == ['1'*32, '2'*32]
        assert operations.snapshot()['running'] == 2
        operations.stop()
        with pytest.raises(TimeoutError):
            callback.call(admission, runtime_epoch='epoch')
        assert requests == ['1'*32, '2'*32]
    finally:
        release.set()
        assert operations.settle(Deadline.after(1))
        operations.collect()
        assert operations.snapshot()['pending'] == 0


def test_late_proxy_subscription_cannot_restart_consumer_after_stop(tmp_path):
    import pytest
    from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations
    from apps.aiops_dsh_runtime.tool_gate import ToolCallGate
    from apps.aiops_dsh_runtime.tool_proxy import ToolProxy
    operations = LifecycleOperations()
    entered, release = threading.Event(), threading.Event()
    calls = []
    class Subscription:
        def drain(self, callback): calls.append('drain')
        def close(self): calls.append('close')
    class Client:
        def subscribe_notifications(self, matches):
            entered.set()
            release.wait()
            return Subscription()
    proxy = ToolProxy(ToolCallGate(request_id_factory=lambda: 'owned'), object(),
        response_dir=tmp_path/'responses', runtime_epoch=lambda: 'epoch', operations=operations)
    try:
        with operations.scope(Deadline.after(.03)):
            with pytest.raises(TimeoutError):
                operations.call(proxy, 'attach', lambda: proxy.attach(Client()))
        assert entered.is_set()
        operations.stop()
        release.set()
        assert operations.settle(Deadline.after(1))
        with operations.scope(Deadline.after(1), cleanup=True):
            proxy.detach()
        operations.collect()
        assert calls == ['close'] and proxy.state == 'stopped'
    finally:
        release.set()
        operations.settle(Deadline.after(1))
        with operations.scope(Deadline.after(1), cleanup=True):
            proxy.detach()
        operations.collect()


def test_late_callback_preparation_does_not_send_after_deadline():
    import pytest
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from apps.aiops_dsh_runtime.gateway_tool_callback import GatewayToolCallback
    from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations
    from apps.aiops_dsh_runtime.tool_gate import Admission
    operations = LifecycleOperations()
    entered, release = threading.Event(), threading.Event()
    sent = []
    def clock():
        entered.set()
        release.wait()
        return 1700000000
    class Opener:
        def open(self, request, **kwargs):
            sent.append(request)
            raise OSError('external failure')
    callback = GatewayToolCallback('https://owned.invalid', 'owned',
        Ed25519PrivateKey.from_private_bytes(b'k'*32), ca_file='no-file', clock=clock,
        nonce=lambda: 'n'*32, timeout=.03, opener=Opener(), operations=operations)
    admission = Admission('a'*32, dict(capability='A'*43, native_id='native',
        input_operation_id='input', request_id='1'*32, tool_call_id='call',
        tool='k8s_deployment_status', tool_version=1, arguments={}))
    try:
        with pytest.raises(TimeoutError):
            callback.call(admission, runtime_epoch='epoch')
        assert entered.is_set() and not sent
    finally:
        release.set()
        assert operations.settle(Deadline.after(1))
        operations.collect()
    assert not sent, 'PUBLIC_LATE_CALLBACK_SENT_AFTER_DEADLINE'
