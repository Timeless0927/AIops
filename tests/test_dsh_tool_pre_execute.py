"""Plugin pre-execute checks at the Cordis seam; native scope tests run separately."""
import json
from pathlib import Path
import subprocess
import threading
import time

import pytest

from test_dsh_tool_proxy_lifecycle import NODE, bridge
from test_dsh_runtime_tool_proxy import fact, notification


@pytest.mark.parametrize('response', ['budget_exhausted', 'grant_expired', 'session_budget_exhausted', 'success'])
def test_budget_errors_return_incomplete_package_and_new_generation_resets_it(tmp_path, response):
    plugin = Path('apps/aiops_dsh_runtime/tool_proxy.js').resolve()
    script = """
import {readFileSync,writeFileSync} from 'node:fs'; import {pathToFileURL} from 'node:url';
const {context}=await import(pathToFileURL(process.argv[3])), host=context('bound');
const {apply}=await import('data:text/javascript;base64,'+Buffer.from(readFileSync(process.argv[1],'utf8')).toString('base64'));
const bindingPath=process.argv[2]+'/binding.json',tool={name:'k8s_deployment_status',version:1,description:'Status',input_schema:{type:'object',properties:{},additionalProperties:false}};
function bind(generation,tools=[tool]) {writeFileSync(bindingPath,JSON.stringify({generation,native_id:'bound',tools,skills:[]}),{mode:0o600})}
let requests=0; const original=process.stdout.write.bind(process.stdout);
process.stdout.write=raw=>{const frame=JSON.parse(raw);if(!frame.params.requestId)return true;
 requests++; const value=process.argv[4]!=='success'?{error:process.argv[4]}:
 {aiops_tool_result_v1:true,fact_id:'fact-1',fact:{fact_id:'fact-1'}};
 writeFileSync(process.argv[2]+'/response-'+frame.params.requestId+'.json',JSON.stringify(value),{mode:0o600});return true};
bind(1);apply(host.ctx,{responseDir:process.argv[2],bindingPath});await host.emit('agent/created',{agent:host.agent});
const exec=(agent=host.agent)=>({agent,name:tool.name,callId:'call-1',signal:new AbortController().signal});
const sameId=await host.before(exec({id:'bound'})),child=await host.before(exec({id:'child'}));
const first=exec();const allowed=await host.before(first);let result,error;
try{result=await host.tools.get(tool.name).execute({},first)}catch(e){error=e.message}
const exhausted=await host.before(exec());
const cached=exec();await host.before(cached);const cachedResult=process.argv[4]!=='success'?await host.tools.get(tool.name).execute({},cached):null;
bind(2);await host.emit('agent/created',{agent:host.agent});const fresh=await host.before(exec());
let resume;const held=new Promise(resolve=>resume=resolve);
const remove=host.ctx.on('tools/pre-execute',async(_exec,next)=>{await held;return next()});
const pending=host.before(exec());
bind(3,[]);await host.emit('agent/created',{agent:host.agent});
resume();const raced=await pending;remove();
const absent=await host.before(exec());
bind(4);await host.emit('agent/created',{agent:host.agent});
const stale=exec(),staleTool=host.tools.get(tool.name);await host.before(stale);bind(5,[]);await host.emit('agent/created',{agent:host.agent});
let staleError;try{await host.tools.get(tool.name)?.execute({},stale)}catch(e){staleError=e.message}
try{await staleTool.execute({},stale)}catch(e){staleError=e.message}
host.dispose();original(JSON.stringify({sameId,child,allowed,exhausted,fresh,absent,raced,staleError,requests,result,cachedResult,error,visible:host.tools.size}));
"""
    completed = subprocess.run([NODE, '--input-type=module', '-e', script, str(plugin), str(tmp_path),
        str(Path('tests/fixtures/dsh_tool_context.mjs').resolve()), response],
        capture_output=True, text=True, timeout=5, check=True)
    value = json.loads(completed.stdout)
    assert value['sameId'] == value['child'] == {'kind': 'deny', 'reason': 'capability_denied'}
    assert value['allowed'] == value['fresh'] == {'kind': 'allow'}
    assert value['exhausted'] == {'kind': 'allow'}
    assert value['absent'] == {'kind': 'deny', 'reason': 'tool_not_allowed'}
    assert value['raced'] == {'kind': 'deny', 'reason': 'capability_denied'}
    assert value['staleError'] == 'capability_denied'
    assert value['requests'] == 1 and value['visible'] == 0
    if response != 'success':
        assert value['result']['error'] == response
        assert value['result']['investigation'] == 'incomplete'
        instruction = {
            'budget_exhausted': 'Evidence budget for this submission is exhausted. Ask the user to explicitly continue the investigation.',
            'grant_expired': 'The tool grant for this submission has expired. Ask the user to explicitly continue to obtain a new grant.',
            'session_budget_exhausted': 'The tool budget for this Chat session is closed. Ask the user to start a new Chat to continue the investigation.',
        }[response]
        assert value['result']['instruction'] == instruction + ' Do not call more tools. Report only what the returned facts verify, list what remains unverified, and state that the investigation is incomplete.'
        assert 'Do not call more tools.' in value['result']['instruction']
        assert value['cachedResult'] == value['result']
    else:
        assert value['result'] == {'aiops_tool_result_v1': True, 'fact_id': 'fact-1', 'fact': {'fact_id': 'fact-1'}}


@pytest.mark.parametrize('budget', [
    {'calls_remaining': 0, 'result_bytes_remaining': 100},
    {'calls_remaining': 7, 'result_bytes_remaining': 0},
    {'calls_remaining': 7, 'result_bytes_remaining': 100},
])
def test_parent_never_infers_exhaustion_from_success_remaining(tmp_path, budget):
    proxy, client, callback = bridge(tmp_path)
    def call(*args, **kwargs):
        return {'status': 'fetched', 'fact': fact(), 'budget': budget}
    callback.call = call
    try:
        client.send(notification())
        response = tmp_path / 'responses' / ('response-' + '1' * 32 + '.json')
        # The response shares the bridge's atomic replacement protocol.
        deadline = time.monotonic() + 1
        while not response.exists() and time.monotonic() < deadline:
            threading.Event().wait(0.005)
        value = json.loads(response.read_text())
        assert 'gateway_budget_exhausted' not in value
        assert value['fact_id'] == fact()['fact_id']
    finally:
        proxy.detach()
