"""Real native frame/file gate; real SDK subscriptions and public unbind seam."""
import importlib.metadata
import json
import os
import socket
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import dsh_tool_native_fixtures
from deepseek_harness.client import HarnessClient
from test_dsh_native_lifetime_integration import until

from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryReceipts
from apps.aiops_dsh_runtime.tool_proxy import ToolProxy


@contextmanager
def notification_case(tmp_path, monkeypatch, request):
    """Install instrumentation before requesting the unchanged native fixture."""
    state = SimpleNamespace(adapters=[], children=[], subscriptions=[], observed={}, consumed=[],
        unbound=threading.Event(), retire=threading.Event(), target=None, held=False,
        sdk_calls=[], close={}, forced=[])

    def audit_servers():
        # Registered before dynamically acquiring native_tools: its existing
        # ExitStack closes servers/threads before this independent final audit.
        cleanup = json.loads((tmp_path / 'fixture-cleanup.json').read_text())
        assert cleanup['forced'] == []
        assert cleanup['waits'] and all(code == 0 for code in cleanup['waits'])
        assert not any(cleanup['fixture_threads_alive'])
        assert cleanup['roots_closed'] == [True]
        for port in cleanup['ports_rebound']:
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(('0.0.0.0', port))
        (tmp_path / 'notification-server-audit.json').write_text(json.dumps(cleanup, indent=2))

    request.addfinalizer(audit_servers)
    popen = subprocess.Popen

    def observe(args, *a, **kw):
        child = popen(args, *a, **kw)
        wrapper = Path(args[0])
        if wrapper.name == 'dsh-clean-env' and wrapper.is_relative_to(tmp_path):
            state.children.append((wrapper, child))
        return child

    monkeypatch.setattr(subprocess, 'Popen', observe)
    adapter_factory = dsh_tool_native_fixtures.DshSdkAdapter

    def sdk_factory(config, **kwargs):
        directory = tmp_path / 'executions' / config.resolved_runtime_dir.name / 'notifications'
        if config.initialize_model:
            directory.mkdir(parents=True)
            patch = directory / 'probe.patch.yml'
            patch.write_text('- insert:\n    - id: capacity-notification-probe\n      name: ' +
                json.dumps(str(Path(__file__).with_name('fixtures') / 'dsh_capacity_notification_probe.js')) +
                '\n      config:\n        directory: ' + json.dumps(str(directory)) + '\n')
            config = replace(config, extra_patches=(*config.extra_patches[:-1], patch, config.extra_patches[-1]))
        adapter = adapter_factory(config, **kwargs)
        if config.initialize_model:
            start = adapter.start
            subscribed = False

            def start_observed():
                nonlocal subscribed
                result = start()
                if subscribed:
                    return result
                subscribed = True  # Public adapter.client re-enters idempotent start.
                subscription = adapter.client.subscribe_notifications(lambda frame: frame.method in {
                    'aiops.dsh.tool-proxy.request', 'aiops.dsh.tool-proxy.registration'})
                state.subscriptions.append(subscription)
                state.observed[directory.parent.name] = []
                state.adapters.append((directory, adapter, subscription))
                return result

            adapter.start = start_observed
        return adapter

    monkeypatch.setattr(dsh_tool_native_fixtures, 'DshSdkAdapter', sdk_factory)
    subscribe = HarnessClient.subscribe_notifications

    def observed_subscription(client, *args, **kwargs):
        subscription = subscribe(client, *args, **kwargs)
        drain = subscription.drain

        def observed_drain(callback):
            def delivered(frame):
                callback(frame)
                if isinstance(getattr(callback, '__self__', None), ToolProxy):
                    state.consumed.append({'method': frame.method, 'params': frame.payload})
            return drain(delivered)

        subscription.drain = observed_drain
        return subscription  # Exact official subscription; no substitute or queued fake frames.

    monkeypatch.setattr(HarnessClient, 'subscribe_notifications', observed_subscription)
    unbind = ToolProxy.unbind

    def held_unbind(proxy):
        result = unbind(proxy)
        if proxy.scope == state.target and not state.held:
            state.held = True
            state.unbound.set()
            assert state.retire.wait(12), 'test did not release real unbind/retirement seam'
        return result

    monkeypatch.setattr(ToolProxy, 'unbind', held_unbind)
    original_request = HarnessClient.request

    def record_request(client, method, params, **kwargs):
        if method in ('session/prompt', 'session/resume'):
            state.sdk_calls.append({'method': method, 'native_id': params['sessionId']})
        return original_request(client, method, params, **kwargs)

    monkeypatch.setattr(HarnessClient, 'request', record_request)

    f = request.getfixturevalue('native_tools')
    state.f = f
    state.deliveries = ImageDeliveryReceipts(tmp_path / 'admission.db')

    def drain_frames(generation):
        _, _, subscription = next(item for item in state.adapters if item[0].parent.name == generation)
        subscription.drain(lambda frame: state.observed[generation].append({
            'method': frame.method, 'params': frame.payload}))
        return state.observed[generation]

    state.frames = drain_frames
    (tmp_path / 'notification-identity.json').write_text(json.dumps({'parent_pid': os.getpid(),
        'versions': {name: importlib.metadata.version(name) for name in
            ('deepseek-harness-sdk', 'deepseek-harness-runtime-bin')}}))
    try:
        yield state
    finally:
        state.retire.set()
        f.model.release.set()
        try:
            state.close['service_close'] = f.service.close()
        except BaseException as error:
            state.close['error'] = type(error).__name__
            raise
        finally:
            for subscription in state.subscriptions:
                subscription.close()
            waits = []
            for wrapper, child in state.children:
                try:
                    code = child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()  # Only this case's exact Popen identity.
                    state.forced.append(child.pid)
                    code = child.wait(timeout=3)
                waits.append({'pid': child.pid, 'wrapper': str(wrapper), 'rc': code})
            root = f.runtime.native_root
            state.close.update(waits=waits, forced=state.forced, root_closed=root.close(),
                lease_files=[p.name for p in root.directory.glob('lease-*.lock')],
                operations_settled=f.runtime.operations.settle(f.runtime.operations.cleanup_deadline(3)),
                flush='unknown', descendant_wait='unknown')
            (tmp_path / 'notification-cleanup.json').write_text(json.dumps(state.close, indent=2))
            assert not state.forced and all(wait['rc'] == 0 for wait in waits)
            assert state.close['root_closed'] is True and state.close['lease_files'] == []
            assert state.close['operations_settled'] is True


def read_json(path):
    return until(lambda: json.loads(path.read_text()) if path.exists() else None, seconds=4)
