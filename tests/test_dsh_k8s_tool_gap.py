"""Fixed gap flows from real Gateway TLS callback to Runtime and plugin."""
from pathlib import Path
import json
import ssl
import subprocess
import threading
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from aiops.contracts.dsh import DshContractError, SCHEMAS, validate
from aiops.contracts.dsh_tool_proxy import ERRORS, TOOL_ERROR_GAPS
from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.gateway_tool_callback import GatewayToolCallback, ToolCallbackError
from apps.aiops_dsh_runtime.tool_gate import ToolCallGate
from apps.aiops_k8s_gateway.tool_callback_http import ToolCallbackHTTPServer
from test_dsh_runtime_https_native import certificates
from test_dsh_runtime_tool_proxy import CallbackResponse, callback_for, notification, gate_for
from test_dsh_tool_proxy_lifecycle import NODE, bridge
from test_gateway_k8s_tool_access import k8s_state


def test_real_signed_callback_produces_fixed_gap_without_raw_text(tmp_path):
    f = k8s_state(tmp_path)
    f.raw['pods'][0]['metadata']['ownerReferences'][0]['uid'] = 'other'
    cert, private = certificates(tmp_path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, private)
    key = Ed25519PrivateKey.generate()
    verifier = RequestVerifier({'callback': key.public_key()},
        roles={'callback': 'dsh_tool_callback'}, permitted_roles={'dsh_tool_callback'})
    server = ToolCallbackHTTPServer(('0.0.0.0', 0), f.core, verifier, tls_context=tls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        callback = GatewayToolCallback('https://127.0.0.1:' + str(server.server_port), 'callback', key,
            ca_file=str(cert), clock=time.time, nonce=lambda: 'A' * 32)
        gate = ToolCallGate(request_id_factory=lambda: '1' * 32)
        from tool_access_fixtures import issuing_input
        gate.bind('native-1', f.grant, input_operation_id=issuing_input(f, f.grant))
        admitted = gate.admit(notification(name='k8s_pods'), now=f.state.now[0])
        with pytest.raises(ToolCallbackError) as exc:
            callback.call(admitted, runtime_epoch='runtime-1')
        assert (exc.value.code, exc.value.gap, str(exc.value)) == (
            'connector_read_failed', 'invalid_response', ERRORS['connector_read_failed'][1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.mark.parametrize('gap', TOOL_ERROR_GAPS)
def test_closed_callback_contract_preserves_only_known_gap(gap):
    value = {'error': {'code': 'connector_read_failed', 'message': 'external text never used', 'gap': gap}}
    validate('DshToolCallResult', value)
    callback, _, _ = callback_for(CallbackResponse(value, 502))
    with pytest.raises(ToolCallbackError) as exc:
        callback.call(gate_for().admit(notification(), now=0), runtime_epoch='epoch-1')
    assert exc.value.gap == gap and str(exc.value) == 'Connector read failed'
    with pytest.raises(DshContractError):
        validate('DshToolCallResult', {'error': {**value['error'], 'gap': 'secret=anything'}})
    with pytest.raises(DshContractError):
        validate('DshToolCallResult', {'error': {**value['error'], 'stdout': 'raw'}})


def test_runtime_parent_consumes_callback_gap_in_response_file(tmp_path):
    proxy, client, callback = bridge(tmp_path)
    def fail(*args, **kwargs):
        raise ToolCallbackError('connector_read_failed', gap='output_truncated')
    callback.call = fail
    try:
        client.send(notification())
        response = tmp_path / 'responses' / ('response-' + '1' * 32 + '.json')
        deadline = time.monotonic() + 2
        while not response.exists() and time.monotonic() < deadline:
            threading.Event().wait(0.005)
        assert json.loads(response.read_text()) == {'error': 'connector_read_failed', 'gap': 'output_truncated'}
    finally:
        proxy.detach()


def test_plugin_returns_fixed_gap_package_through_registered_tool(tmp_path):
    plugin = Path('apps/aiops_dsh_runtime/tool_proxy.js').resolve()
    script = """
import {readFileSync,writeFileSync} from 'node:fs'; import {pathToFileURL} from 'node:url';
const {context}=await import(pathToFileURL(process.argv[3])),host=context('bound');
const {apply}=await import('data:text/javascript;base64,'+Buffer.from(readFileSync(process.argv[1],'utf8')).toString('base64'));
const bindingPath=process.argv[2]+'/binding.json',original=process.stdout.write.bind(process.stdout);
process.stdout.write=raw=>{const frame=JSON.parse(raw);if(!frame.params.requestId)return true;
 writeFileSync(process.argv[2]+'/response-'+frame.params.requestId+'.json',
 JSON.stringify({error:'connector_read_failed',gap:'output_truncated',message:'untrusted external text'}),{mode:0o600});return true};
writeFileSync(bindingPath,JSON.stringify({generation:1,native_id:'bound',tools:[{name:'k8s_pods',version:1,
 description:'Pods',input_schema:{type:'object',properties:{},additionalProperties:false}}],skills:[]}),{mode:0o600});
apply(host.ctx,{responseDir:process.argv[2],bindingPath});await host.emit('agent/created',{agent:host.agent});
const exec={agent:host.agent,name:'k8s_pods',callId:'call-1',signal:new AbortController().signal};
if((await host.before(exec)).kind!=='allow')throw new Error('denied');
const result=await host.tools.get('k8s_pods').execute({},exec);host.dispose();original(JSON.stringify(result));
"""
    result = subprocess.run([NODE, '--input-type=module', '-e', script, str(plugin), str(tmp_path),
        str(Path('tests/fixtures/dsh_tool_context.mjs').resolve())], capture_output=True, text=True, timeout=5, check=True)
    assert json.loads(result.stdout) == {'error': 'connector_read_failed', 'gap': 'output_truncated',
        'message': 'Kubernetes read could not be verified. No fact was delivered.'}
