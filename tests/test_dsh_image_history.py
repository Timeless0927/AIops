"""Actual JS projection over a deterministic official sessionQuery seam."""

import json
import copy
from pathlib import Path
import subprocess

import pytest

from apps.aiops_dsh_runtime.service import RuntimeService


SCRIPT = r'''
import { promises as fs } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
const plugin = await import(pathToFileURL(process.argv[2]).href)
const mode = process.argv[3]
const root = await fs.mkdtemp(path.join(os.tmpdir(), 'aiops-image-projection-'))
const internalRoot = '/private/aiops-synthetic/attachments'
const envelope = JSON.stringify({aiops_input_v1:true, purpose:'chat', operation_id:'image-operation',
  model_revision:'revision-1', runtime_epoch:'dispatch-epoch-1',profile_digest:'a'.repeat(64), content:'Explain image', facts:[]})
const e = (seq,type,data) => ({seq,type,data,time:0})
const events = [e(0,'turn/start',{}), e(1,'user/message',{source:{kind:'user'},content:[
  {type:'text',text:envelope}, {type:'image',attachment:{attachmentId:'sha256:synthetic',mediaType:'image/png'}}
]}), e(2,'assistant/message',{message:{content:[{type:'text',text:mode === 'path'
  ? internalRoot+'/v1/normalized/private-image.png' : mode === 'base64'
  ? 'data:image/png;base64,'+'A'.repeat(120) : 'Visible model answer'}]}}),
  ...(mode === 'offload' ? [e(3,'image/offload',{targets:[{seq:1,imageIndexes:[0]}]})] : []),
  e(4,'turn/end',{reason:{kind:'completed'}})]
if (mode === 'multi') events.push(e(5,'turn/start',{}),e(6,'user/message',{source:{kind:'user'},content:[
  {type:'text',text:JSON.stringify({aiops_input_v1:true,purpose:'chat',operation_id:'second-operation',model_revision:'revision-2',
    runtime_epoch:'dispatch-epoch-2',profile_digest:'a'.repeat(64),content:'Continue same image',facts:[]})}
]}),e(7,'assistant/message',{message:{content:[{type:'text',text:'Second answer'}]}}),e(8,'turn/end',{reason:{kind:'completed'}}))
if (mode.startsWith('boundary-')) {
  events[1].data.content = events[1].data.content.filter(block=>block.type==='text')
  if (mode === 'boundary-missing-end' || mode === 'boundary-borrowed-end') events.pop()
  if (mode === 'boundary-missing-start') events.shift()
  if (mode === 'boundary-borrowed-end') events.push(e(5,'turn/start',{}),e(6,'user/message',{
    source:{kind:'user'},content:[{type:'text',text:JSON.stringify({...JSON.parse(envelope),operation_id:'later-operation'})}]
  }),e(7,'assistant/message',{message:{content:[{type:'text',text:'Later answer'}]}}),e(8,'turn/end',{reason:{kind:'completed'}}))
  if (mode === 'boundary-duplicate-user' || mode === 'boundary-foreign-user') {
    events[2].seq = 3
    events.splice(2,0,e(2,'user/message',{source:{kind:mode === 'boundary-foreign-user' ? 'system' : 'user'},
      content:[{type:'text',text:envelope}]}))
  }
  if (mode === 'boundary-failed' || mode === 'boundary-interrupted') events.at(-1).data.reason.kind = mode.slice(9)
}
let cleanup, notices=[]
const originalWrite=process.stdout.write.bind(process.stdout)
process.stdout.write=data=>{notices.push(JSON.parse(data)); return true}
const ctx={get:()=>({root:internalRoot}), sessionQuery:{readSession:async()=>({session:{id:'native-1'},events}),
  traceEvent:async({seq})=>({target:{sessionId:'native-1'},sourceEventSeqs:seq>0?[seq-1]:[]})},
  sessionPersistence:{stat:async()=>null},effect:fn=>{cleanup=fn()}}
plugin.apply(ctx,{requestDir:root})
for (const [index,kind] of ['history','view','trace'].entries()) {
  const requestId=String(index).repeat(32)
  await fs.writeFile(path.join(root,`request-${requestId}.json`),JSON.stringify({requestId,
    sessionId:'native-1',kind,afterSeq:-1,limit:mode === 'multi' && kind === 'history' ? 3 : 50,eventSeq:null}))
}
if (mode === 'multi') await fs.writeFile(path.join(root,`request-${'3'.repeat(32)}.json`),JSON.stringify({requestId:'3'.repeat(32),
  sessionId:'native-1',kind:'history',afterSeq:2,limit:50,eventSeq:null}))
for(let attempts=0;attempts<100 && notices.length<(mode === 'multi' ? 4 : 3);attempts++) await new Promise(r=>setTimeout(r,10))
cleanup?.()
process.stdout.write=originalWrite
await fs.rm(root,{recursive:true,force:true})
originalWrite(JSON.stringify(notices)+'\n')
'''


@pytest.mark.parametrize("mode", ["normal", "offload", "path", "base64"])
def test_official_image_projection_tracks_refs_and_never_exports_blocks_or_internal_paths(tmp_path, mode):
    script = tmp_path / "image-history.mjs"
    script.write_text(SCRIPT)
    completed = subprocess.run(["node", str(script), str(Path("apps/aiops_dsh_runtime/native_history_query.js").resolve()), mode],
                               check=True, capture_output=True, text=True, timeout=10)
    notices = json.loads(completed.stdout)
    assert len(notices) == 3 and all(item["params"]["ok"] for item in notices)
    values = {item["params"]["requestId"][0]: item["params"]["result"] for item in notices}
    view = values["1"]
    assert view["input_operation_id"] == "image-operation" and view["model_revision"] == "revision-1"
    assert view["image_count"] == 1 and view["image_offloaded"] == (mode == "offload")
    history = values["0"]["events"]
    answer = next(item for item in history if item["type"] == "answer")
    assert answer["display"]["input_id"] == "image-operation"
    assert "sha256:synthetic" not in completed.stdout
    assert "/private/aiops-synthetic" not in completed.stdout and "data:image/png;base64" not in completed.stdout
    assert '"type": "image"' not in completed.stdout
    if mode in {"path", "base64"}:
        assert view["result"]["text"].startswith("Content omitted:")
    if mode == "offload":
        assert any("delivery incomplete" in item["display"]["summary"] for item in history)


def test_official_pages_keep_each_operation_dispatch_identity_and_sequences(tmp_path):
    script = tmp_path / "image-pages.mjs"
    script.write_text(SCRIPT)
    completed = subprocess.run(["node", str(script), str(Path("apps/aiops_dsh_runtime/native_history_query.js").resolve()), "multi"],
                               check=True, capture_output=True, text=True, timeout=10)
    values = {item["params"]["requestId"][0]: item["params"]["result"] for item in json.loads(completed.stdout)}
    assert values["0"]["has_more"] and values["0"]["next_seq"] == 2
    first, second = values["0"]["turn_proofs"], values["3"]["turn_proofs"]
    assert [(t["input_operation_id"], t["model_revision"], t["input_runtime_epoch"], t["input_seq"],
             t["turn_start_seq"], t["turn_end_seq"], t["image_count"]) for t in [*first, *second]] == [
        ("image-operation", "revision-1", "dispatch-epoch-1", 1, 0, 4, 1),
        ("second-operation", "revision-2", "dispatch-epoch-2", 6, 5, 8, 1)]
    assert values["1"]["input_runtime_epoch"] == "dispatch-epoch-2"
    assert all(t["input_profile_digest"] == "a" * 64 for t in [*first, *second])


@pytest.mark.parametrize("mode,eligible", [
    ("completed", ["image-operation", "image-operation"]),
    ("missing-start", []), ("missing-end", []),
    ("borrowed-end", ["later-operation", "later-operation"]),
    ("duplicate-user", []), ("foreign-user", []), ("failed", []), ("interrupted", []),
])
def test_actual_native_turn_boundaries_gate_handoff_proof(tmp_path, mode, eligible):
    script = tmp_path / "handoff-boundaries.mjs"
    script.write_text(SCRIPT)
    completed = subprocess.run(
        ["node", str(script), str(Path("apps/aiops_dsh_runtime/native_history_query.js").resolve()), f"boundary-{mode}"],
        check=True, capture_output=True, text=True, timeout=10,
    )
    notices = json.loads(completed.stdout)
    assert len(notices) == 3 and all(item["params"]["ok"] for item in notices)
    native = next(item["params"]["result"] for item in notices if item["params"]["requestId"][0] == "0")

    class ReadOnlyAdapter:
        alive = True

        def query(self, native_id, **kwargs):
            assert native_id == "native-1" and kwargs["kind"] == "history"
            return copy.deepcopy(native)

    service = RuntimeService(ReadOnlyAdapter(), verify_profile=lambda: "a" * 64)
    history = service.history("native-1")
    assert [event["handoff_proof"]["input_id"] for event in history["events"] if "handoff_proof" in event] == eligible
    if mode == "borrowed-end":
        assert all("handoff_proof" not in event for event in history["events"] if event["seq"] < 5)
