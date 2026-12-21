"""Runtime admission and signed callback budget evidence, without native or models."""
import itertools
import json
import ssl
import threading
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.gateway_tool_callback import GatewayToolCallback, ToolCallbackError
from apps.aiops_dsh_runtime.tool_gate import Admission, Rejection, ToolCallGate
from apps.aiops_k8s_gateway.tool_callback_http import ToolCallbackHTTPServer
from apps.aiops_k8s_gateway.tool_access import ToolLimits
from test_dsh_runtime_https_native import certificates
from test_dsh_runtime_tool_proxy import grant, notification
from test_dsh_tool_proxy_lifecycle import bridge
from test_gateway_tool_budget import issue
from tool_access_fixtures import tool_state, rows


def response(path):
    deadline = time.monotonic() + 3
    while not path.exists() and time.monotonic() < deadline:
        threading.Event().wait(.005)
    return json.loads(path.read_text())


@pytest.mark.parametrize("code", ["session_budget_exhausted", "grant_expired", "budget_exhausted"])
def test_parent_first_denial_forwarded_then_exact_code_cached_and_rebind_resets(tmp_path, code):
    proxy, client, callback = bridge(tmp_path)
    seen = []
    def fail(*args, **kwargs):
        seen.append(1)
        raise ToolCallbackError(code)
    callback.call = fail
    try:
        for i in (1, 2):
            key = str(i) * 32
            client.send(notification(requestId=key))
            assert response(tmp_path / 'responses' / ('response-' + key + '.json')) == {'error': code}
        assert len(seen) == 1
        proxy.bind('native-1', grant(capability='B' * 43), input_operation_id='input-2')
        client.send(notification(requestId='3' * 32))
        assert response(tmp_path / 'responses' / ('response-' + '3' * 32 + '.json')) == {'error': code}
        assert len(seen) == 2
    finally:
        proxy.detach()


def test_gate_forwards_expired_and_more_than_max_calls_without_gateway_evidence():
    ids = itertools.count()
    gate = ToolCallGate(request_id_factory=lambda: f'{next(ids):032x}')
    gate.bind('native-1', grant(expires_at='1970-01-01T00:00:01Z', max_calls=1), input_operation_id='input-1')
    for _ in range(4):
        admitted = gate.admit(notification(), now=10**12)
        assert isinstance(admitted, Admission)
        gate.settle(admitted.request_id)
    first, second = [gate.admit(notification(), now=10**12) for _ in range(2)]
    assert gate.admit(notification(), now=0) == Rejection('tool_busy')
    gate.record_denial(first.request_id, 'budget_exhausted')
    gate.record_denial(second.request_id, 'session_budget_exhausted')
    assert gate.admit(notification(), now=0) == Rejection('session_budget_exhausted')
    gate.bind('native-1', grant(), input_operation_id='input-2')
    gate.record_denial(first.request_id, 'session_budget_exhausted')
    assert isinstance(gate.admit(notification(), now=0), Admission)


@pytest.mark.parametrize('code', ['session_budget_exhausted', 'grant_expired', 'budget_exhausted'])
def test_real_gateway_signed_callback_leaves_exact_durable_denial(tmp_path, code):
    f = tool_state(tmp_path, limits=ToolLimits(max_result_bytes=1) if code == 'budget_exhausted' else None)
    if code == 'session_budget_exhausted':
        f.grant = issue(f, 1)
    elif code == 'grant_expired':
        f.state.now[0] += 900
    cert, private = certificates(tmp_path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, private)
    key = Ed25519PrivateKey.generate()
    verifier = RequestVerifier({'callback': key.public_key()}, roles={'callback': 'dsh_tool_callback'},
                               permitted_roles={'dsh_tool_callback'})
    server = ToolCallbackHTTPServer(('0.0.0.0', 0), f.core, verifier, tls_context=tls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        callback = GatewayToolCallback('https://127.0.0.1:' + str(server.server_port), 'callback', key,
            ca_file=str(cert), clock=time.time, nonce=lambda: 'A' * 32)
        gate = ToolCallGate(request_id_factory=lambda: '1' * 32)
        from tool_access_fixtures import issuing_input
        gate.bind('native-1', f.grant, input_operation_id=issuing_input(f, f.grant))
        admitted = gate.admit(notification(), now=f.state.now[0])
        assert isinstance(admitted, Admission)
        with pytest.raises(ToolCallbackError) as exc:
            callback.call(admitted, runtime_epoch='runtime-1')
        assert exc.value.code == code
        assert rows(f, 'tool_calls')[-1]['error_code'] == code
        assert rows(f, 'tool_session_anchors') == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.mark.parametrize('code', ['session_budget_exhausted', 'grant_expired', 'budget_exhausted'])
def test_registered_plugin_parent_and_gateway_budget_chain(tmp_path, code):
    """Actual registered JS -> parent -> signed TLS -> SQLite -> fixed JS package."""
    from pathlib import Path
    import subprocess
    from test_dsh_tool_proxy_lifecycle import NODE

    f = tool_state(tmp_path, limits=ToolLimits(max_result_bytes=1) if code == 'budget_exhausted' else None)
    if code == 'session_budget_exhausted':
        f.grant = issue(f, 1)
    elif code == 'grant_expired':
        f.state.now[0] += 900
    cert, private = certificates(tmp_path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, private)
    key = Ed25519PrivateKey.generate()
    verifier = RequestVerifier({'callback': key.public_key()}, roles={'callback': 'dsh_tool_callback'},
                               permitted_roles={'dsh_tool_callback'})
    server = ToolCallbackHTTPServer(('0.0.0.0', 0), f.core, verifier, tls_context=tls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    proxy, client, _ = bridge(tmp_path)
    proxy._callback = GatewayToolCallback('https://127.0.0.1:' + str(server.server_port), 'callback', key,
        ca_file=str(cert), clock=time.time, nonce=lambda: 'A' * 32)
    proxy._runtime_epoch = lambda: 'runtime-1'
    from tool_access_fixtures import issuing_input
    proxy.bind('native-1', f.grant, input_operation_id=issuing_input(f, f.grant))
    script = """
import {readFileSync} from 'node:fs'; import {pathToFileURL} from 'node:url';
const {context}=await import(pathToFileURL(process.argv[3])),host=context('native-1');
const {apply}=await import('data:text/javascript;base64,'+Buffer.from(readFileSync(process.argv[1],'utf8')).toString('base64'));
apply(host.ctx,{responseDir:process.argv[2],bindingPath:process.argv[2]+'/../tool-binding.json'});
await host.emit('agent/created',{agent:host.agent});
const results=[];
for(let i=0;i<2;i++){
 const exec={agent:host.agent,name:'k8s_deployment_status',callId:'call-'+i,signal:new AbortController().signal};
 if((await host.before(exec)).kind!=='allow')throw new Error('denied');
 results.push(await host.tools.get(exec.name).execute({},exec));
}
host.dispose(); console.log(JSON.stringify({results}));
"""
    child = subprocess.Popen([NODE, '--input-type=module', '-e', script,
        str(Path('apps/aiops_dsh_runtime/tool_proxy.js').resolve()), str(tmp_path / 'responses'),
        str(Path('tests/fixtures/dsh_tool_context.mjs').resolve())], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True)
    try:
        registration = json.loads(child.stdout.readline())
        client.send(registration['params'], registration['method'])
        request = json.loads(child.stdout.readline())
        client.send(request['params'], request['method'])
        stdout, stderr = child.communicate(timeout=5)
        assert child.returncode == 0, stderr
        first, cached = json.loads(stdout)['results']
        instruction = {
            'budget_exhausted': 'Evidence budget for this submission is exhausted. Ask the user to explicitly continue the investigation.',
            'grant_expired': 'The tool grant for this submission has expired. Ask the user to explicitly continue to obtain a new grant.',
            'session_budget_exhausted': 'The tool budget for this Chat session is closed. Ask the user to start a new Chat to continue the investigation.',
        }[code]
        assert first == cached == {'error': code, 'investigation': 'incomplete', 'instruction':
            instruction + ' Do not call more tools. Report only what the returned facts verify, list what remains unverified, and state that the investigation is incomplete.'}
        assert len(rows(f, 'tool_calls')) == 1
        assert rows(f, 'tool_calls')[0]['error_code'] == code
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
        proxy.detach()
        server.shutdown()
        server.server_close()
        thread.join(2)
