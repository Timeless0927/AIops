"""Real rc2 + production tool owners, with loopback model and Connector replies."""
from contextlib import ExitStack
import socket
import subprocess

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import replace
import itertools
import json
from pathlib import Path
import secrets
import ssl
import threading
import time
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
from apps.aiops_dsh_runtime.gateway_tool_callback import GatewayToolCallback
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_transport import ModelTransport
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshSdkAdapter
from apps.aiops_dsh_runtime.service import RuntimeService
from apps.aiops_dsh_runtime.tool_gate import ToolCallGate
from apps.aiops_dsh_runtime.tool_proxy import ToolProxy
from apps.aiops_k8s_gateway.tool_callback_http import ToolCallbackHTTPServer
from test_dsh_runtime_https_native import certificates
from test_dsh_runtime_service import DIGEST, input_for
from tool_access_fixtures import tool_state


class LoopbackModel(BaseHTTPRequestHandler):
    def log_message(self, *_): pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        state = self.server.state
        state.calls.append(body)
        messages = body['messages']
        tool_done = messages[-1]['role'] == 'tool'
        tools = [entry['function']['name'] for entry in body.get('tools', [])]
        scripted = state.respond(body) if state.respond is not None else None
        if state.hold and not tool_done:
            state.entered.set()
            assert state.release.wait(20)
        if scripted is not None and not isinstance(scripted, dict):
            delta, finish = scripted
        elif isinstance(scripted, dict):
            pass  # The explicit HTTP/SSE response is serialized below.
        elif 'readiness_probe' in tools:
            if tool_done:
                text = messages[-1]['content']
                if isinstance(text, list): text = ''.join(item.get('text', '') for item in text)
                delta, finish = {'role': 'assistant', 'content': text}, 'stop'
            else:
                text = json.dumps(messages)
                # Probe prompt contains one JSON envelope; nonce is fixed by this fixture.
                assert state.nonce in text
                delta, finish = self.tool('readiness_probe', json.dumps({'nonce': state.nonce})), 'tool_calls'
        elif tool_done:
            delta, finish = {'role': 'assistant', 'content': 'NATIVE_TOOL_OK'}, 'stop'
        else:
            delta, finish = self.tool('k8s_deployment_status', '{}'), 'tool_calls'
        usage = None
        if isinstance(scripted, dict):
            if 'http_error' in scripted:
                self.send_response(scripted.get('status', 400))
                self.send_header('Content-Type', 'application/json')
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(json.dumps(scripted['http_error']).encode())
                self.close_connection = True
                return
            delta, finish = scripted['delta'], scripted['finish']
            usage = scripted.get('usage')
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Connection', 'close')
        self.end_headers()
        for item, reason in ((delta, None), ({}, finish)):
            value = {'id': 'local-fixture', 'object': 'chat.completion.chunk', 'created': 0, 'model': body['model'],
                     'choices': [{'index': 0, 'delta': item, 'finish_reason': reason}]}
            self.wfile.write(b'data: ' + json.dumps(value).encode() + b'\n\n')
        if usage is not None:
            self.wfile.write(b'data: ' + json.dumps({'id': 'local-fixture',
                'object': 'chat.completion.chunk', 'created': 0, 'model': body['model'],
                'choices': [], 'usage': usage}).encode() + b'\n\n')
        self.wfile.write(b'data: [DONE]\n\n')
        self.wfile.flush()
        self.close_connection = True

    @staticmethod
    def tool(name, arguments):
        return {'role': 'assistant', 'tool_calls': [{'index': 0, 'id': 'call_1', 'type': 'function',
                'function': {'name': name, 'arguments': arguments}}]}


@pytest.fixture
def native_tools(tmp_path, request, monkeypatch):
    pytest.importorskip('deepseek_harness')
    options = getattr(request, 'param', None)
    limits = options.get('limits') if isinstance(options, dict) else options
    gateway = tool_state(tmp_path, limits=limits)
    control = SimpleNamespace(calls=[], respond=None, hold=False, entered=threading.Event(), release=threading.Event(), nonce='s1-probe-nonce')
    with ExitStack() as stack:
        children, servers, threads, roots = [], [], [], []
        popen = subprocess.Popen
        def observe(args, *a, **kw):
            child = popen(args, *a, **kw)
            if Path(args[0]).name == 'dsh-clean-env':
                children.append(child)
                with (tmp_path / 'native-created.jsonl').open('a') as stream:
                    stream.write(json.dumps({'pid': child.pid, 'parent': __import__('os').getpid(), 'wrapper': str(args[0])}) + '\n')
            return child
        monkeypatch.setattr(subprocess, 'Popen', observe)
        def audit():
            forced = []
            for child in children:
                if child.poll() is None:
                    child.kill()
                    forced.append(child.pid)
                child.wait(timeout=3)
            rebound = []
            for server in servers:
                with socket.socket() as probe:
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    probe.bind(('0.0.0.0', server.server_port))
                    rebound.append(server.server_port)
            (tmp_path / 'fixture-cleanup.json').write_text(json.dumps({
                'pids': [p.pid for p in children], 'waits': [p.returncode for p in children], 'forced': forced,
                'fixture_threads_alive': [t.is_alive() for t in threads],
                'ports_rebound': rebound, 'roots_closed': [root.close() for root in roots], 'flush': 'unknown'}))
            assert not any(t.is_alive() for t in threads)
        stack.callback(audit)
        model = ThreadingHTTPServer(('0.0.0.0', 0), LoopbackModel)
        servers.append(model)
        stack.callback(model.server_close)
        model.state = control
        certificate, private = certificates(tmp_path)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(certificate, private)
        key = Ed25519PrivateKey.generate()
        callback_server = ToolCallbackHTTPServer(('0.0.0.0', 0), gateway.core,
            RequestVerifier({'s1-callback': key.public_key()}, roles={'s1-callback': 'dsh_tool_callback'},
                            permitted_roles={'dsh_tool_callback'}), tls_context=tls)
        servers.append(callback_server)
        stack.callback(callback_server.server_close)
        threads = [threading.Thread(target=server.serve_forever, daemon=False) for server in (model, callback_server)]
        for server, thread in zip((model, callback_server), threads):
            thread.start()
            stack.callback(thread.join, 2)
            stack.callback(server.shutdown)
        callback = GatewayToolCallback(f'https://127.0.0.1:{callback_server.server_port}', 's1-callback', key,
            ca_file=str(certificate), clock=time.time, nonce=lambda: secrets.token_hex(16))
        ids = itertools.count(1)
        replay_dir = tmp_path / 'replay'
        replay_dir.mkdir()
        replay_patch = tmp_path / 'replay.patch.yml'
        replay_patch.write_text('- insert:\n    - id: s1-test-tool-replay\n      name: ' +
            json.dumps(str(Path(__file__).with_name('fixtures') / 'dsh_tool_replay.js')) +
            '\n      config:\n        directory: ' + json.dumps(str(replay_dir)) + '\n')
        control_dir = tmp_path / 'control'
        control_dir.mkdir()
        (control_dir / 'settings.json').write_text('{}')
        control_patch = tmp_path / 'control.patch.yml'
        control_patch.write_text('- insert:\n    - id: s1-test-scope-probe\n      name: ' +
            json.dumps(str(Path(__file__).with_name('fixtures') / 'dsh_tool_scope_probe.js')) +
            '\n      config:\n        directory: ' + json.dumps(str(control_dir)) + '\n')
        if isinstance(options, dict) and options.get('observe_scheduling'):
            with control_patch.open('a') as stream:
                stream.write('    - id: s2-scheduling-observer\n      name: ' +
                    json.dumps(str(Path(__file__).with_name('fixtures') / 'dsh_s2_scheduling_observer.js')) +
                    '\n      config:\n        directory: ' + json.dumps(str(control_dir)) + '\n')
        endpoint = f'http://s1-fixture.svc.cluster.local:{model.server_port}/v1'
        targets = ApprovedModelTargets([{'endpoint': endpoint, 'endpoint_scope': 'cluster_internal', 'protocol': 'openai-completions'}])
        transports = []
        def transport_factory(revision, targets, **kwargs):
            transport = ModelTransport(revision, targets, resolver=lambda _host, _port: ['127.0.0.1'], **kwargs)
            transports.append(transport)
            return transport
        scopes = {}
        def proxy_factory(identity):
            scope = tmp_path / 'executions' / identity['child_generation']
            (scope / 'control').mkdir(parents=True)
            (scope / 'replay').mkdir()
            (scope / 'control/settings.json').write_text((control_dir / 'settings.json').read_text())
            proxy = ToolProxy(ToolCallGate(request_id_factory=lambda: f'{next(ids):032x}'), callback,
                response_dir=scope / 'responses', runtime_epoch=lambda: identity['runtime_epoch'],
                clock=lambda: gateway.state.now[0], operations=runtime.operations)
            for source, directory in ((replay_patch, 'replay'), (control_patch, 'control')):
                (scope / source.name).write_text(source.read_text().replace(
                    json.dumps(str(tmp_path / directory)), json.dumps(str(scope / directory))))
            proxy.scope = scope
            scopes[identity['native_id']] = proxy
            fixture.proxy, fixture.binding_path, fixture.response_dir = proxy, scope / 'tool-binding.json', scope / 'responses'
            return proxy
        native_root = NativeRoot.acquire(tmp_path / 'home')
        roots.append(native_root)
        stack.callback(native_root.close)
        def sdk_factory(config):
            if config.initialize_model:
                scope = tmp_path / 'executions' / config.resolved_runtime_dir.name
                config = replace(config, extra_patches=(*config.extra_patches[:-1],
                    scope / replay_patch.name, scope / control_patch.name, config.extra_patches[-1]))
            lease = native_root.lease()
            try:
                return DshSdkAdapter(config, lease=lease, operations=runtime.operations)
            except BaseException:
                native_root.retire(lease, deadline=runtime.operations.cleanup_deadline(2))
                raise
        runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=tmp_path / 'home', workspace=tmp_path / 'work',
            runtime_dir=tmp_path / 'runtime', extra_patches=(Path('apps/aiops_dsh_runtime/readonly.patch.yml').resolve(),)),
            targets, tool_proxy_factory=proxy_factory,
            transport_factory=transport_factory, sdk_factory=sdk_factory, native_root=native_root)
        stack.callback(runtime.close)
        from test_dsh_input_delivery import admission_case
        _, _, deliveries, provider = admission_case(tmp_path)
        service = RuntimeService(runtime, verify_profile=lambda: DIGEST, image_receipts=deliveries, model_provider=provider)
        stack.callback(service.close)
        revision = replace(provider.provider_for_new_job(), endpoint=endpoint, endpoint_scope='cluster_internal', model='s1-model', timeout_seconds=30,
            **(options.get('revision_fields', {}) if isinstance(options, dict) else {}))
        fixture = SimpleNamespace(gateway=gateway, model=control, runtime=runtime, service=service, proxy=None,
                                  revision=revision, root=tmp_path, callback_server=callback_server, transports=transports)

        def issue(native_id='native-1'):
            context_id = 'chat-1' if native_id == 'native-1' else 'chat-' + native_id
            gateway.contexts[context_id] = native_id
            gateway.health = service.health()
            return gateway.issue(context_id=context_id, native_id=native_id)

        def submit(native_id='native-1', *, action='start', tool_grant=None, attachments=()):
            from tool_access_fixtures import issuing_input
            operation_id = issuing_input(gateway, tool_grant) if tool_grant is not None else f'native-op-{next(ids)}'
            value = {**input_for(service, action=action, operation_id=operation_id),
                     'purpose': 'chat', 'attachments': list(attachments), 'facts': [], 'model_revision': revision.revision}
            if action != 'start': value['expected_cursor'] = service.view(native_id)['cursor']
            return service.submit(native_id, value, tool_grant=tool_grant)

        def replay(native_id='native-1'):
            identifier = f'{next(ids):032x}'
            scoped_replay = scopes[native_id].scope / 'replay'
            target = scoped_replay / f'replay-{identifier}.json'
            temp = target.with_suffix('.tmp')
            temp.write_text(json.dumps({'sessionId': native_id, 'requestId': identifier}))
            temp.replace(target)
            response = scopes[native_id].scope / 'responses' / f'response-{identifier}.json'
            deadline = time.monotonic() + 5
            while not response.exists():
                if time.monotonic() >= deadline: raise AssertionError('real child replay did not receive response')
                threading.Event().wait(0.01)
            value = json.loads(response.read_text())
            response.unlink()
            return value

        def inspect_native(action, agent_id='native-1', **extra):
            identifier = secrets.token_hex(16)
            selected = scopes.get(agent_id, fixture.proxy)
            commands = selected.scope / 'control'
            command = commands / f'command-{identifier}.json'
            temporary = command.with_suffix('.tmp')
            temporary.write_text(json.dumps({'action': action, 'agent_id': agent_id, **extra}))
            temporary.replace(command)
            result = commands / f'result-{identifier}.json'
            deadline = time.monotonic() + 5
            while not result.exists() and time.monotonic() < deadline:
                threading.Event().wait(0.01)
            if not result.exists():
                raise AssertionError('rc2 scope fixture did not respond for owned execution ' + agent_id)
            value = json.loads(result.read_text())
            result.unlink()
            return value

        def settings(**value):
            temporary = control_dir / 'settings.tmp'
            temporary.write_text(json.dumps(value))
            temporary.replace(control_dir / 'settings.json')
            for proxy in scopes.values():
                (proxy.scope / 'control/settings.json').write_text(json.dumps(value))

        fixture.issue, fixture.submit, fixture.replay = issue, submit, replay
        fixture.control, fixture.settings = inspect_native, settings
        service.start()
        with service.management_guard(): service.activate(revision)
        # Real Gateway stages read current service health on every invocation.
        gateway.core = gateway.build(runtime_health=lambda **_budget: service.health())
        callback_server.tool_access = gateway.core
        try:
            yield fixture
        finally:
            control.release.set()
