"""Exact failed registration feedback and complete revocation at the Host seam."""
import json
from pathlib import Path
import subprocess

import pytest

from test_dsh_tool_proxy_lifecycle import NODE


PROBE = r'''
import {readFileSync, writeFileSync} from 'node:fs'
import {pathToFileURL} from 'node:url'
const {context} = await import(pathToFileURL(process.argv[3]))
const host = context('bound'), providers = new Map(), frames = []
host.ctx.skills = {registerProvider: create => {
  const provider = create({signal: new AbortController().signal, invalidate() {}})
  providers.set(provider.name, provider)
  return () => providers.delete(provider.name)
}}
const {apply} = await import(pathToFileURL(process.argv[1]))
const bindingPath = process.argv[2] + '/tool-binding.json'
const original = process.stdout.write.bind(process.stdout)
process.stdout.write = raw => {frames.push(JSON.parse(raw)); return true}
const tool = {name:'sensor_read', version:7, description:'Read sensor',
  input_schema:{type:'object', properties:{}, additionalProperties:false}}
const valid = generation => ({generation,native_id:'bound',tools:[tool],skills:[{
  name:'sensor-guide-v7',description:'Guide',content:'Read the sensor'}]})
const bind = value => writeFileSync(bindingPath,JSON.stringify(value),{mode:0o600})
const exec = () => ({agent:host.agent,name:tool.name,callId:'call-1',signal:new AbortController().signal})
const established = process.argv[4] === 'existing'
bind(established ? valid(1) : {generation:7,native_id:'failed-agent',tools:[],skills:[]})
apply(host.ctx,{responseDir:process.argv[2],bindingPath})
let pending, saved, staleTool, oldSkill
if (established) {
  await host.emit('agent/created',{agent:host.agent})
  staleTool = host.tools.get(tool.name)
  saved = exec()
  if ((await host.before(saved)).kind !== 'allow') throw new Error('valid binding denied')
  oldSkill = await providers.get('aiops-tool-grant').get({locator:'sensor-guide-v7'},{scope:host.agent})
  if (!oldSkill) throw new Error('valid skill missing')
  pending = staleTool.execute({},saved).then(value=>({value}),error=>({error:error.message}))
}
const bad = {...valid(established ? 2 : 7),native_id:'failed-agent'}
if (process.argv[5] === 'duplicate') bad.tools.push({...tool,version:8})
if (process.argv[5] === 'tools') bad.tools = {}
if (process.argv[5] === 'skills') bad.skills = [{name:'invalid_skill'}]
if (process.argv[5] === 'schema') bad.tools[0] = {...tool,input_schema:null}
bind(bad)
let creationError
try {await host.emit('agent/created',{agent:host.agent})} catch(error) {creationError=error.message}
const failed = frames.filter(frame=>frame.method==='aiops.dsh.tool-proxy.registration' && frame.params.status==='failed')
const oldResult = pending ? await pending : null
const live = {tools:host.tools.size,providers:providers.size,
  listeners:host.listeners.get('tools/pre-execute')?.size ?? 0}
let staleError
if (saved) try {await staleTool.execute({},saved)} catch(error) {staleError=error.message}
const requests = frames.filter(frame=>frame.method==='aiops.dsh.tool-proxy.request').length
bind(valid(8))
await host.emit('agent/created',{agent:host.agent})
const restored = {tools:host.tools.size,providers:providers.size,
  listeners:host.listeners.get('tools/pre-execute')?.size ?? 0}
host.dispose()
original(JSON.stringify({failed,creationError,oldResult,staleError,requests,live,restored}))
'''


@pytest.mark.parametrize('previous', ['initial', 'existing'])
@pytest.mark.parametrize('invalid', ['duplicate', 'tools', 'skills', 'schema'])
def test_failed_ack_uses_received_generation_and_cleans_every_registration(tmp_path, previous, invalid):
    completed = subprocess.run([NODE, '--input-type=module', '-e', PROBE,
        str(Path('apps/aiops_dsh_runtime/tool_proxy.js').resolve()), str(tmp_path),
        str(Path('tests/fixtures/dsh_tool_context.mjs').resolve()), previous, invalid],
        capture_output=True, text=True, timeout=5, check=True)
    value = json.loads(completed.stdout)
    assert [frame['params'] for frame in value['failed']] == [{
        'generation': 2 if previous == 'existing' else 7,
        'native_id': 'failed-agent', 'status': 'failed'}]
    assert value['creationError']
    assert value['live'] == {'tools': 0, 'providers': 0, 'listeners': 0}
    assert value['restored'] == {'tools': 1, 'providers': 1, 'listeners': 1}
    if previous == 'existing':
        assert value['oldResult'] == {'error': 'capability_denied'}
        assert value['staleError'] == 'capability_denied' and value['requests'] == 1
    else:
        assert value['oldResult'] is None and value['requests'] == 0
