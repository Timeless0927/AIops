"""Actual history and per-input Hosts expose their own bound loopback listeners."""
from contextlib import contextmanager
from dataclasses import replace
import http.client
import json
import os
import shutil
from pathlib import Path
import threading

import pytest

from aiops.contracts.dsh_model_provider import ProviderRevision
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig
from apps.aiops_dsh_runtime.web_profile import prepare
from apps.aiops_dsh_runtime.web_routing import WebRouteError
from test_dsh_native_execution import identity



@contextmanager
def signed_routes(runtime, epoch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from aiops.security.request_signature import RequestVerifier
    from apps.aiops_dsh_runtime.http import RuntimeHTTPServer
    from apps.aiops_dsh_runtime.web_routing import RuntimeWebRouter
    from test_dsh_runtime_http import signed
    key = Ed25519PrivateKey.generate()
    class Service:
        def health(self): return {'ready': True, 'runtime_epoch': epoch}
        def web_epoch(self): return epoch
    router = RuntimeWebRouter(runtime, runtime_epoch=lambda: epoch)
    server = RuntimeHTTPServer(('127.0.0.1', 0), Service(),
        RequestVerifier({'gateway': key.public_key()}, permitted_roles={'gateway'}),
        tls_context=None, web_router=router)
    worker = threading.Thread(target=server.serve_forever); worker.start()
    def request(path, body=b'', method='GET'):
        connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
        try:
            connection.request(method, path, body=body, headers={
                **signed(key, method, path, body, epoch=epoch), 'Content-Type': 'application/json'})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()
    try:
        yield router, request
    finally:
        server.shutdown(); server.server_close(); worker.join(3)
        assert not worker.is_alive()



def prepare_test_home(home):
    # An accepted offline profile may be reused independently of concurrent client-lock work.
    source = os.environ.get('AIOPS_TEST_DSH_WEB_HOME')
    if source:
        source = Path(source)
        shutil.copytree(source/'profiles/aiops-web', home/'profiles/aiops-web')
        return
    archives = os.environ.get('AIOPS_TEST_DSH_WEB_ARCHIVES')
    if not archives:
        pytest.skip('Supply offline rc2 archives or an accepted prepared profile')
    prepare(home, Path(archives))


def test_actual_history_input_retire_next_child_and_cleanup(tmp_path):
    home = tmp_path/'dsh'
    prepare_test_home(home)
    native = NativeRoot.acquire(home)
    target = {'endpoint': 'http://fixture.svc.cluster.local:49152/v1',
              'endpoint_scope': 'cluster_internal', 'protocol': 'openai-completions'}
    revision = ProviderRevision('revision', target['endpoint'], 'cluster_internal', 'model', 10, 'synthetic')
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=home, workspace=tmp_path/'work',
        runtime_dir=tmp_path/'runtime', profile='aiops-web', shutdown_timeout_seconds=10,
        extra_patches=(Path(__file__).resolve().parents[1]/'apps/aiops_dsh_runtime/readonly.patch.yml',)),
        ApprovedModelTargets([target]), native_root=native)
    observations, endpoints, closed = [], [], False
    def observe(native_id=None):
        route = runtime.web_route(runtime_epoch='epoch', native_id=native_id)
        endpoint = route.endpoint
        assert endpoint.lease_id and endpoint.pid > 1
        connection = http.client.HTTPConnection(endpoint.origin.removeprefix('http://'), timeout=3)
        try:
            connection.request('GET', '/', headers={'Host': 'dsh-host.internal'})
            response = connection.getresponse()
            assert response.status == 401
            response.read()
        finally:
            connection.close()
        endpoints.append(endpoint)
        observations.append({**route.descriptor(), 'origin': endpoint.origin, 'pid': endpoint.pid,
                             'lease_id': endpoint.lease_id, 'unauthenticated_status': 401})
        return route
    try:
        runtime.start()
        initial = observe()
        runtime.activate(revision)
        history = observe()
        assert history.endpoint != initial.endpoint
        cold_history = observe('native')
        assert history.endpoint == cold_history.endpoint
        assert history.child_generation != cold_history.child_generation
        first = identity()
        runtime.prepare_input(first)
        child = observe('native')
        with signed_routes(runtime, 'epoch') as (router, request):
            status, body = request(router.prefix+'/route', json.dumps({'native_id': 'native'}).encode(), 'POST')
            assert status == 200 and json.loads(body) == child.descriptor()
            mount = router.mount(json.loads(body))
            assert request(mount)[0] == 401  # The actual Host still rejects missing admission.
            wrong = {**child.descriptor(), 'child_generation': 'obsolete'}
            assert request(router.mount(wrong))[0] == 409
        assert child.owner_kind == 'input' and child.child_generation == first['child_generation']
        assert child.endpoint != history.endpoint and observe() == history
        assert runtime.retire_input(first) is True
        cold = observe('native')
        assert cold.owner_kind == 'history' and cold.endpoint == history.endpoint
        with pytest.raises(WebRouteError):
            runtime.web_route(runtime_epoch='epoch', native_id='native', child_generation=child.child_generation)
        second = identity('next', 'next-generation')
        runtime.prepare_input(second)
        next_child = observe('native')
        assert next_child.child_generation == second['child_generation']
        assert next_child.endpoint.lease_id != child.endpoint.lease_id
        assert runtime.retire_input(second) is True
        closed = runtime.close() is None and native.close()
    finally:
        runtime.close()
        root_closed = native.close()
        (tmp_path/'endpoint-evidence.json').write_text(json.dumps({'hosts': observations,
            'runtime_closed': closed, 'native_root_closed': root_closed,
            'model_calls': 0, 'prompts': 0, 'scope': 'real Host startup and unprompted input ownership only'}, indent=2))
    assert closed and root_closed
    for endpoint in set(endpoints):
        with pytest.raises(ProcessLookupError):
            os.kill(endpoint.pid, 0)


def test_actual_input_routes_while_streaming_then_retires_and_continues(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from apps.aiops_dsh_runtime.service import RuntimeService
    from apps.aiops_dsh_runtime.model_transport import ModelTransport
    from test_dsh_input_delivery import admission_case
    from test_dsh_runtime_service import input_for
    home = tmp_path/'dsh'
    prepare_test_home(home)
    calls, stages = [], []
    entered, release = threading.Event(), threading.Event()
    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            assert self.headers['Authorization'] == 'Bearer synthetic-m2b-key'
            calls.append({'path': self.path, 'model': body['model']})
            self.send_response(200); self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Connection', 'close'); self.end_headers()
            def chunk(delta, finish=None):
                payload = {'id': 'm2b', 'object': 'chat.completion.chunk', 'created': 1,
                    'model': body['model'], 'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}
                self.wfile.write(('data: '+json.dumps(payload)+'\n\n').encode()); self.wfile.flush()
            chunk({'role': 'assistant', 'content': 'M2B_'})
            entered.set()
            assert release.wait(15)
            chunk({'content': 'REPLY_'+str(len(calls))}); chunk({}, 'stop')
            self.wfile.write(b'data: [DONE]\n\n'); self.wfile.flush(); self.close_connection = True
    model = ThreadingHTTPServer(('0.0.0.0', 0), Model)
    worker = threading.Thread(target=model.serve_forever); worker.start()
    native = NativeRoot.acquire(home)
    target = {'endpoint': f'http://fixture.svc.cluster.local:{model.server_port}/v1',
              'endpoint_scope': 'cluster_internal', 'protocol': 'openai-completions'}
    _, _, receipts, owner = admission_case(tmp_path)
    revision = replace(owner.provider_for_new_job(), endpoint=target['endpoint'], endpoint_scope='cluster_internal',
                       api_key='synthetic-m2b-key', image_input_supported=False)
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=home, workspace=tmp_path/'work',
        runtime_dir=tmp_path/'runtime', profile='aiops-web', shutdown_timeout_seconds=10,
        extra_patches=(Path(__file__).resolve().parents[1]/'apps/aiops_dsh_runtime/readonly.patch.yml',)),
        ApprovedModelTargets([target]), native_root=native,
        transport_factory=lambda revision, targets, **kw: ModelTransport(revision, targets,
            resolver=lambda *_: ['127.0.0.1'], **kw))
    service = RuntimeService(runtime, verify_profile=lambda: 'a'*64, model_provider=owner, image_receipts=receipts)
    closed = None
    try:
        service.start(); service.activate(revision)
        epoch = service.runtime_epoch
        cold = runtime.web_route(runtime_epoch=epoch, native_id='native-1')
        for index in (1, 2):
            entered.clear(); release.clear()
            value = {**input_for(service, action='start' if index == 1 else 'continue', operation_id=f'input-{index}'),
                     'purpose': 'chat', 'facts': [], 'attachments': []}
            if index == 2:
                value['expected_cursor'] = service.view('native-1')['cursor']
            try:
                assert service.submit('native-1', value)[0] == 202
                assert entered.wait(10)
                live = runtime.web_route(runtime_epoch=epoch, native_id='native-1')
                record = receipts.lookup_operation(value['operation_id'])
                assert live.owner_kind == 'input' and live.child_generation == record['child_generation']
                assert live.endpoint != cold.endpoint
                assert runtime.web_route(runtime_epoch=epoch).endpoint == cold.endpoint
                # Re-observation/reconnection cannot create another SDK prompt/model request.
                assert runtime.web_route(runtime_epoch=epoch, native_id='native-1') == live
                assert len(calls) == index
                stages.append({'stage': 'streaming', **live.descriptor(), 'pid': live.endpoint.pid,
                               'origin': live.endpoint.origin, 'model_calls': len(calls)})
            finally:
                release.set()
            assert service.drain(20)
            settled = runtime.web_route(runtime_epoch=epoch, native_id='native-1')
            assert settled.owner_kind == 'history' and settled.endpoint == cold.endpoint
            assert receipts.lookup_operation(value['operation_id'])['quiesced'] == 1
            assert service.view('native-1')['result']['text'] == 'M2B_REPLY_'+str(index)
            with pytest.raises(WebRouteError):
                runtime.web_route(runtime_epoch=epoch, native_id='native-1', child_generation=live.child_generation)
            stages.append({'stage': 'retired', **settled.descriptor(), 'model_calls': len(calls)})
        assert stages[0]['child_generation'] != stages[2]['child_generation']
        assert len(calls) == 2
    finally:
        release.set()
        try:
            service.drain(20)
            closed = service.close()
        finally:
            root_closed = native.close()
            model.shutdown(); model.server_close(); worker.join(3)
            (tmp_path/'input-evidence.json').write_text(json.dumps({'stages': stages, 'model_calls': len(calls),
                'service_closed': closed, 'native_root_closed': root_closed, 'model_stopped': not worker.is_alive(),
                'scope': 'actual SDK/ModelTransport/receipt, deterministic local text; no browser/client factory'}, indent=2))
    assert closed and root_closed and not worker.is_alive()
