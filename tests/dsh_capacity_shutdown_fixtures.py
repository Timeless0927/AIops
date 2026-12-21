"""N2 owned native resources and two independently gated model requests.

Reuse the accepted config, durable owners and input producer. This fixture only
adds shutdown/fault observation; it does not replace the SDK or native runtime.
"""
import importlib.metadata
import json
import os
import socket
import subprocess
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_dsh_input_delivery import admission_case
from test_dsh_native_lifetime_integration import config, until
from test_dsh_runtime_capacity import capacity_input

from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_transport import ModelTransport
from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
from apps.aiops_dsh_runtime.service import RuntimeService
from apps.aiops_dsh_runtime.tool_gate import ToolCallGate
from apps.aiops_dsh_runtime.tool_proxy import ToolProxy


@contextmanager
def native_shutdown_case(tmp_path, monkeypatch):
    """Keep exact Popen/lease/E identities, including failures before yield."""
    kinds = ('interactive', 'alert')
    state = SimpleNamespace(path=tmp_path, requests=[], events=[], errors=[], children=[],
        identities={}, proxy_by_class={}, cleanup={}, close_results=[], injected=[],
        arrived={kind: threading.Event() for kind in kinds},
        release={kind: threading.Event() for kind in kinds},
        finished={kind: threading.Event() for kind in kinds})
    lock, blocked = threading.Lock(), set()
    root = service = server_thread = server = None
    operations = LifecycleOperations()
    state.operations = operations

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_): pass

        def do_POST(self):
            kind = None
            try:
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                raw = json.dumps(body)
                kind = next(kind for kind in kinds if 'N2_' + kind in raw)
                with lock:
                    state.requests.append(kind)
                    blocked.add(kind)
                    state.events.append({'arrived': kind, 'blocked': sorted(blocked), 'at': time.monotonic()})
                state.arrived[kind].set()
                if not state.release[kind].wait(25):
                    raise TimeoutError('N2 model gate was not released')
                chunks = [{'id': 'n2-shared-id', 'object': 'chat.completion.chunk', 'created': 1,
                    'model': body['model'], 'choices': [{'index': 0, 'delta': delta, 'finish_reason': reason}]}
                    for delta, reason in (({'role': 'assistant', 'content': 'N2 answer ' + kind}, None), ({}, 'stop'))]
                payload = (''.join('data: ' + json.dumps(chunk) + '\n\n' for chunk in chunks)
                           + 'data: [DONE]\n\n').encode()
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Content-Length', str(len(payload)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass  # A test may terminate only its exact native writer.
            except BaseException as error:  # noqa: BLE001 - preserve owned server errors
                state.errors.append(type(error).__name__)
            finally:
                self.close_connection = True
                with lock:
                    blocked.discard(kind)
                if kind is not None:
                    state.finished[kind].set()

    original_popen = subprocess.Popen

    def observe(args, *a, **kw):
        child = original_popen(args, *a, **kw)
        wrapper = Path(args[0])
        if wrapper.name == 'dsh-clean-env' and wrapper.is_relative_to(tmp_path):
            generation = wrapper.parent.name if wrapper.parent.parent.name == 'executions' else None
            entry = {'process': child, 'generation': generation, 'wrapper': str(wrapper)}
            state.children.append(entry)
            with (tmp_path / 'native-created.jsonl').open('a') as stream:
                stream.write(json.dumps({'pid': child.pid, 'parent': os.getpid(),
                    'generation': generation, 'wrapper': str(wrapper)}) + '\n')
        return child

    monkeypatch.setattr(subprocess, 'Popen', observe)

    def close_owned():
        if service is not None:
            try:
                result = service.close(deadline=operations.cleanup_deadline(8))
                state.close_results.append({'result': result})
            except BaseException as error:  # noqa: BLE001 - cleanup still accounts for owned processes
                state.close_results.append({'error': type(error).__name__})
        state.cleanup['operations_settled'] = operations.settle(operations.cleanup_deadline(4))

    def audit():
        forced, waits = [], []
        for entry in state.children:
            process = entry['process']
            try:
                code = process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()  # Exact Popen created by this case, never a guessed group.
                forced.append(process.pid)
                code = process.wait(timeout=3)
            waits.append({'pid': process.pid, 'generation': entry['generation'], 'rc': code})
        if root is not None:
            state.cleanup.update(root_closed=root.close(),
                lease_files=[path.name for path in root.directory.glob('lease-*.lock')])
        if server is not None:
            with socket.socket() as port_probe:
                port_probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                port_probe.bind(('0.0.0.0', server.server_port))
            state.cleanup['model_port_rebound'] = True
        if server_thread is not None:
            state.cleanup['server_thread_stopped'] = not server_thread.is_alive()
        state.cleanup.update(waits=waits, forced=forced, injected=state.injected,
            close_results=state.close_results, model_errors=state.errors, model_requests=state.requests,
            overlap=state.events, flush='unknown', descendant_wait='unknown')
        (tmp_path / 'n2-cleanup.json').write_text(json.dumps(state.cleanup, indent=2))
        assert not state.errors
        assert server_thread is None or not server_thread.is_alive()
        assert state.cleanup.get('operations_settled', True)
        assert forced == [], state.cleanup
        # These rc2 cases (including the explicit SIGTERM case) require actual
        # wait0; this is not a flush or all-descendants certificate.
        assert all(wait['rc'] == 0 for wait in waits), state.cleanup
        if root is not None:
            assert state.cleanup['root_closed'] is True
            assert state.cleanup['lease_files'] == []
        if server is not None:
            assert state.cleanup['model_port_rebound'] is True

    with ExitStack() as cleanup:
        cleanup.callback(audit)
        server = ThreadingHTTPServer(('0.0.0.0', 0), Model)
        server.daemon_threads = False
        cleanup.callback(server.server_close)
        server_thread = threading.Thread(target=server.serve_forever, name='n2-owned-model', daemon=False)
        server_thread.start()
        cleanup.callback(server_thread.join, 2)
        cleanup.callback(server.shutdown)
        (tmp_path / 'model-identity.json').write_text(json.dumps({'pid': os.getpid(),
            'thread': server_thread.ident, 'bind': server.server_address,
            'versions': {name: importlib.metadata.version(name) for name in
                ('deepseek-harness-sdk', 'deepseek-harness-runtime-bin')}}))
        _, _, deliveries, provider = admission_case(tmp_path)
        endpoint = f'http://n2-model.svc.cluster.local:{server.server_port}/v1'
        base = replace(config(tmp_path, endpoint), initialize_model=False, request_timeout_seconds=5)
        root = NativeRoot.acquire(base.dsh_home)
        cleanup.callback(root.close)
        targets = ApprovedModelTargets([{'endpoint': endpoint, 'endpoint_scope': 'cluster_internal',
            'protocol': 'openai-completions'}])

        def proxy_factory(identity):
            state.identities[identity['capacity_class']] = dict(identity)
            proxy = ToolProxy(ToolCallGate(request_id_factory=lambda: uuid.uuid4().hex),
                SimpleNamespace(call=lambda *_a, **_kw: pytest.fail('N2 does not request tools')),
                response_dir=tmp_path / 'executions' / identity['child_generation'] / 'responses',
                runtime_epoch=lambda: identity['runtime_epoch'], max_workers=2, operations=operations)
            state.proxy_by_class[identity['capacity_class']] = proxy
            return proxy

        runtime = NativeModelRuntime(base, targets, native_root=root, operations=operations,
            tool_proxy_factory=proxy_factory,
            transport_factory=lambda revision, targets, **kw: ModelTransport(revision, targets,
                resolver=lambda *_: ['127.0.0.1'], operations=operations, **kw))
        cleanup.callback(close_owned)
        # Keep Runtime cleanup even if facade construction itself fails.
        cleanup.callback(lambda: runtime.close(deadline=operations.cleanup_deadline(8)) if service is None else None)
        service = RuntimeService(runtime, verify_profile=lambda: 'a' * 64,
            model_provider=provider, image_receipts=deliveries, operations=operations)
        state.service, state.deliveries, state.root = service, deliveries, root
        state.runtime = runtime
        state.until = until
        state.input = lambda kind, operation=None: {
            **capacity_input(service, kind, operation), 'content': 'N2_' + kind}
        state.row = lambda kind: deliveries.lookup_operation(kind)
        state.save = lambda name, value: (tmp_path / (name + '.json')).write_text(json.dumps(value, indent=2))
        try:
            service.start()
            service.activate(replace(provider.provider_for_new_job(), endpoint=endpoint, endpoint_scope='cluster_internal'))
            yield state
        finally:
            for event in state.release.values():
                event.set()
