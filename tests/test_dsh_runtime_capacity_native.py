"""Actual rc2 dual-child capacity delta with deterministic local HTTP gates."""
import json
import os
import socket
import subprocess
import threading
import time
import uuid
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_dsh_input_delivery import admission_case
from test_dsh_native_lifetime_integration import config
from test_dsh_runtime_capacity import capacity_input

from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_transport import ModelTransport
from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
from apps.aiops_dsh_runtime.service import RuntimeErrorResponse, RuntimeService
from apps.aiops_dsh_runtime.tool_gate import ToolCallGate
from apps.aiops_dsh_runtime.tool_proxy import ToolProxy


@pytest.mark.parametrize('first,scenario', [('interactive', 'text'), ('alert', 'text'),
    ('interactive', 'image-text'), ('alert', 'text-image'), ('interactive', 'planning-text')])
def test_real_two_classes_block_together_finish_in_reverse_and_preserve_failure_watermark(tmp_path, monkeypatch, first, scenario):
    second = 'alert' if first == 'interactive' else 'interactive'
    arrived = {kind: threading.Event() for kind in ('interactive', 'alert')}
    release = {kind: threading.Event() for kind in arrived}
    requests, overlap, errors = [], [], []
    lock = threading.Lock()
    blocked = set()

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_POST(self):
            kind = None
            try:
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                raw = json.dumps(body)
                kind = next(kind for kind in arrived if 'S2_' + kind in raw)
                with lock:
                    requests.append(kind)
                    blocked.add(kind)
                    overlap.append({'arrived': kind, 'blocked': sorted(blocked), 'at': time.monotonic()})
                arrived[kind].set()
                if not release[kind].wait(20): raise TimeoutError('controlled model release timeout')
                with lock: blocked.remove(kind)
                if kind == second:
                    self.send_response(401)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                else:
                    answer = (json.dumps({'status': 'needs_input', 'question': 'S2 target?'})
                              if scenario == 'planning-text' else 'answer ' + kind)
                    chunks = [{'id': 'same-call-id', 'object': 'chat.completion.chunk', 'created': 1,
                        'model': body['model'], 'choices': [{'index': 0, 'delta': delta, 'finish_reason': reason}]}
                        for delta, reason in (({'role': 'assistant', 'content': answer}, None), ({}, 'stop'))]
                    payload = (''.join('data: ' + json.dumps(chunk) + '\n\n' for chunk in chunks) + 'data: [DONE]\n\n').encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except BaseException as error:  # noqa: BLE001 - preserve owned model errors
                errors.append(repr(error))
            finally:
                self.close_connection = True

    server = ThreadingHTTPServer(('0.0.0.0', 0), Model)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=False, name='s8a-capacity-model')
    server_thread.start()
    (tmp_path/'model-identity.json').write_text(json.dumps({'pid': os.getpid(), 'bind': server.server_address}))
    _, _, deliveries, provider = admission_case(tmp_path)
    endpoint = f'http://s8a-capacity.svc.cluster.local:{server.server_port}/v1'
    revision = replace(provider.provider_for_new_job(), endpoint=endpoint, endpoint_scope='cluster_internal')
    base = replace(config(tmp_path, endpoint), initialize_model=False)
    root = NativeRoot.acquire(base.dsh_home)
    targets = ApprovedModelTargets([{'endpoint': endpoint, 'endpoint_scope': 'cluster_internal', 'protocol': 'openai-completions'}])
    children, proxies = [], []
    original_popen = subprocess.Popen
    def observe(args, *a, **kw):
        child = original_popen(args, *a, **kw)
        if Path(args[0]).name == 'dsh-clean-env':
            children.append(child)
            with (tmp_path/'native-created.jsonl').open('a') as stream:
                stream.write(json.dumps({'pid': child.pid, 'parent': os.getpid(), 'wrapper': str(args[0])}) + '\n')
        return child
    monkeypatch.setattr(subprocess, 'Popen', observe)
    def proxy_factory(identity):
        proxy = ToolProxy(ToolCallGate(request_id_factory=lambda: uuid.uuid4().hex),
            SimpleNamespace(call=lambda *_a, **_kw: pytest.fail('no tool was requested')),
            response_dir=tmp_path/'executions'/identity['child_generation']/'responses',
            runtime_epoch=lambda: identity['runtime_epoch'], max_workers=2, operations=runtime.operations)
        proxies.append(proxy)
        return proxy
    runtime = NativeModelRuntime(base, targets, native_root=root, tool_proxy_factory=proxy_factory,
        transport_factory=lambda revision, targets, **kw: ModelTransport(revision, targets,
            resolver=lambda *_: ['127.0.0.1'], operations=runtime.operations, **kw))
    service = RuntimeService(runtime, verify_profile=lambda: 'a'*64, model_provider=provider, image_receipts=deliveries)
    cleanup = {}
    try:
        service.start()
        service.activate(revision)
        for native_id, kind in (('A', first), ('B', second)):
            value = {**capacity_input(service, kind), 'content': 'S2_' + kind}
            if scenario in {'image-text', 'text-image'} and kind == 'interactive':
                from image_input_fixtures import image_attachment
                value.update(purpose='chat', facts=[], attachments=[image_attachment()])
            if scenario == 'planning-text' and native_id == 'A':
                from test_dsh_runtime_change_planning_service import planning_input

                from aiops.contracts.dsh_change_planning import planning_digest
                value = planning_input(service, kind)
                value['planning']['context'] = 'S2_' + kind
                value['input_digest'] = planning_digest(value['planning'])
            assert service.submit(native_id, value)[0] == 202
            assert arrived[kind].wait(5), kind
            if native_id == 'A':
                with pytest.raises(RuntimeErrorResponse) as same:
                    service.submit('A', capacity_input(service, second, 'same-native'))
                assert (same.value.status, same.value.code) == (409, 'input_in_progress')
        assert any(len(event['blocked']) == 2 for event in overlap), overlap
        assert requests == [first, second]
        assert len(proxies) == 2 and len(children) == 4
        for kind in (first, second):
            with pytest.raises(RuntimeErrorResponse) as busy:
                service.submit('busy-' + kind, capacity_input(service, kind, 'busy-' + kind))
            assert busy.value.status == 429 and busy.value.payload()['admission']['dispatch_state'] == 'not_dispatched'
        with pytest.raises(RuntimeErrorResponse), service.management_guard():
            pytest.fail('native inputs exclude management')
        release[second].set()
        until = time.monotonic() + 8
        while not deliveries.lookup_operation(second)['quiesced'] and time.monotonic() < until:
            threading.Event().wait(.02)
        assert deliveries.lookup_operation(second)['quiesced'] == 1
        assert service.snapshot()[first]['occupied'] == 1 and service.snapshot()[second]['occupied'] == 0
        assert provider.detail()['availability']['reason_code'] == 'authentication_failed'
        release[first].set()
        assert service.drain(8)
        assert provider.detail()['availability']['reason_code'] == 'authentication_failed'
        if scenario == 'planning-text':
            assert json.loads(service.change_plan_result('A')['output']['text'])['status'] == 'needs_input'
        else:
            assert service.view('A')['result']['text'] == 'answer ' + first
        if scenario == 'image-text':
            assert service.view('A')['image_delivery']['state'] == 'complete'
        assert service.view('B')['execution'] == 'failed'
        for _ in range(2):
            assert service.history('A')['events']
            if scenario == 'planning-text':
                assert service.change_plan_result('A')['execution'] == 'completed'
            else:
                assert service.view('A')['result']['text'] == 'answer ' + first
        assert requests == [first, second]
        assert service.close() is True
        assert all(child.wait(timeout=3) == 0 for child in children)
        assert root.close()
        (tmp_path/'capacity-result.json').write_text(json.dumps({'first': first, 'requests': requests,
            'overlap': overlap, 'pids': [p.pid for p in children], 'waits': [p.returncode for p in children],
            'provider_reason': provider.detail()['availability']['reason_code'], 'flush': 'unknown'}))
    finally:
        for event in release.values(): event.set()
        try:
            cleanup['service_close'] = service.close()
        except BaseException as error:  # noqa: BLE001 - still stop only owned children
            cleanup['close_error'] = type(error).__name__
        forced = []
        for child in children:
            if child.poll() is None:
                child.kill()
                forced.append(child.pid)
            child.wait(timeout=3)
        server.shutdown()
        server.server_close()
        server_thread.join(2)
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(('0.0.0.0', server.server_port))
        cleanup.update(forced=forced, waits=[p.returncode for p in children], root_closed=root.close(),
                       model_thread_stopped=not server_thread.is_alive(), model_port_rebound=True, model_errors=errors)
        (tmp_path/'capacity-cleanup.json').write_text(json.dumps(cleanup))
        assert not errors and not server_thread.is_alive()
