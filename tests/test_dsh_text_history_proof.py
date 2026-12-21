"""Actual JS projection + public Admission/history reads over a synthetic ledger."""
import json
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest

from apps.aiops_dsh_runtime.admission import Admission
from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryReceipts
from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository
from apps.aiops_dsh_runtime.service import RuntimeService

SCRIPT = r'''
import { promises as fs } from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { pathToFileURL } from 'node:url'
const plugin = await import(pathToFileURL(process.argv[2]).href)
const mode = process.argv[3]
const root = await fs.mkdtemp(path.join(os.tmpdir(), 'text-history-proof-'))
const e = (seq,type,data) => ({seq,type,data,time:0})
const envelope = {aiops_input_v1:true,purpose:'chat',operation_id:'input-1',model_revision:'revision-1',
  runtime_epoch:'dispatch-epoch',profile_digest:'a'.repeat(64),capacity_class:'interactive',content:'Question',facts:[]}
const events = [e(1,'turn/start',{turn:1}),
  ...(['runtime-context','unknown-source','invalid-context','duplicate-context'].includes(mode)
    ? [e(4,'user/message',{source:{kind:'runtime-context',form:'snapshot',
    sections:[{name:'working-directory:current'},{name:'sandbox:policy'}]},content:[{type:'text',text:'Synthetic runtime context'}]})] : []),
  e(5,'user/message',{source:{kind:'user'},content:[{type:'text',text:JSON.stringify(envelope)},
    ...(mode === 'image' ? [{type:'image',attachment:{attachmentId:'synthetic-image',mediaType:'image/png'}}] : [])]}),
  e(10,'assistant/message',{message:{content:[{type:'text',text:'Visible answer'}]}}),
  e(12,'turn/end',{turn:1,reason:{kind:'completed'}})]
if (mode === 'missing-start') events.shift()
if (mode === 'missing-end') events.pop()
if (mode === 'unknown-source') events[1].data.source.kind = 'system'
if (mode === 'invalid-context') events[1].data.source.sections[1].name = 'unknown-context'
if (mode === 'duplicate-context') {
  events[1].seq = 2
  events.splice(2,0,{...events[1],seq:4})
}
if (mode === 'duplicate-user') events.splice(2,0,e(6,'user/message',{
  source:{kind:'user'},content:[{type:'text',text:JSON.stringify(envelope)}]}))
let cleanup
const notices=[]
const original=process.stdout.write.bind(process.stdout)
process.stdout.write=data=>{notices.push(JSON.parse(data));return true}
const ctx={sessionPersistence:{stat:async()=>null},
  sessionQuery:{readSession:async()=>({session:{id:'native-1'},events}),
    traceEvent:async()=>({target:{sessionId:'native-1'},sourceEventSeqs:[]})},
  effect:fn=>{cleanup=fn()}}
try {
  plugin.apply(ctx,{requestDir:root})
  for (const [index,kind] of ['view','history'].entries()) {
    const requestId=String(index).repeat(32)
    await fs.writeFile(path.join(root,`request-${requestId}.json`),JSON.stringify({requestId,
      sessionId:'native-1',kind,afterSeq:-1,limit:50,eventSeq:null}))
  }
  for(let attempts=0;attempts<100 && notices.length<2;attempts++) await new Promise(r=>setTimeout(r,10))
} finally {
  cleanup?.()
  process.stdout.write=original
  await fs.rm(root,{recursive:true,force:true})
}
original(JSON.stringify(notices)+'\n')
'''


def projections(tmp_path, mode):
    script = tmp_path / "projection.mjs"
    script.write_text(SCRIPT)
    result = subprocess.run(
        ["node", str(script), str(Path("apps/aiops_dsh_runtime/native_history_query.js").resolve()), mode],
        check=True, capture_output=True, text=True, timeout=10,
    )
    notices = json.loads(result.stdout)
    assert len(notices) == 2 and all(item["params"]["ok"] for item in notices)
    return {"view" if item["params"]["requestId"][0] == "0" else "history": item["params"]["result"]
            for item in notices}


class ReadOnlyAdapter:
    alive = True

    def __init__(self, values):
        self.values = values

    def query(self, native_id, **kwargs):
        assert native_id == "native-1"
        return deepcopy(self.values[kwargs.get("kind", "view")])


def store_for(tmp_path, view, state):
    store = ImageDeliveryReceipts(ModelProviderRepository(tmp_path / "runtime.db").db_path)
    value = {"operation_id": "input-1", "model_revision": "revision-1", "runtime_epoch": "dispatch-epoch",
             "profile_digest": "a" * 64, "capacity_class": "interactive", "child_generation": "child-1",
             "request_digest": "b" * 64}
    identity = {"native_id": "native-1", **value}
    store.reserve("native-1", value, -1, view["image_count"])
    store.mark_attempting(identity)
    store.mark_accepted(identity)
    if state == "complete":
        # Synthetic transport observation through the public persistence API.
        # No trusted_end flag, raw DB editing or model invocation.
        store.freeze("native-1", "input-1", view, {"state": "complete", "error_code": None},
                     identity=identity, parent={"identity": identity, "admitted": 1,
                         "settled": 1, "failed": 0, "pending": 0})
        store.mark_quiesced(identity, fenced=True)
    return store


@pytest.mark.parametrize("mode", ["normal", "runtime-context"])
def test_completed_text_history_keeps_answer_with_exact_parent_proof(tmp_path, mode):
    values = projections(tmp_path, mode)
    store = store_for(tmp_path, values["view"], "complete")
    adapter = ReadOnlyAdapter(values)
    admission = Admission(adapter, verify_profile=lambda: "a" * 64, image_receipts=store)
    service = RuntimeService(adapter, verify_profile=lambda: "a" * 64, image_receipts=store)
    assert service.view("native-1")["result"]["text"] == "Visible answer"
    assert service.view("native-1")["execution"] == "completed"
    histories = (admission.query("native-1", kind="history"), service.history("native-1"))
    for history in histories:
        answer = next(event for event in history["events"] if event["seq"] == 10)
        assert answer["type"] == "answer"
        assert answer["display"]["text"] == "Visible answer"


@pytest.mark.parametrize("mode", ["unknown-source", "duplicate-user", "invalid-context", "duplicate-context"])
def test_history_rejects_ambiguous_business_input_and_context(tmp_path, mode):
    values = projections(tmp_path, mode)
    assert values["history"]["turn_proofs"] == []
    store = store_for(tmp_path, values["view"], "complete")
    adapter = ReadOnlyAdapter(values)
    admission = Admission(adapter, verify_profile=lambda: "a" * 64, image_receipts=store)
    service = RuntimeService(adapter, verify_profile=lambda: "a" * 64, image_receipts=store)
    histories = (admission.query("native-1", kind="history"), service.history("native-1"))
    for history in histories:
        answer = next(event for event in history["events"] if event["seq"] == 10)
        assert answer["type"] == "status" and "text" not in answer["display"]
        assert "handoff_proof" not in answer


@pytest.mark.parametrize("failure", ["missing-parent", "wrong-input", "missing-native-proof", "incomplete-image"])
def test_history_rejects_unproved_input_and_image_answers(tmp_path, failure):
    values = projections(tmp_path, "image" if failure == "incomplete-image" else "normal")
    store = store_for(tmp_path, values["view"], "pending" if failure in {"missing-parent", "incomplete-image"} else "complete")
    if failure == "wrong-input":
        values["history"]["turn_proofs"][0]["input_operation_id"] = "another-input"
    if failure == "missing-native-proof":
        values["history"]["turn_proofs"] = []
    adapter = ReadOnlyAdapter(values)
    admission = Admission(adapter, verify_profile=lambda: "a" * 64, image_receipts=store)
    service = RuntimeService(adapter, verify_profile=lambda: "a" * 64, image_receipts=store)
    for history in (admission.query("native-1", kind="history"), service.history("native-1")):
        answer = next(event for event in history["events"] if event["seq"] == 10)
        assert answer["type"] == "status" and "text" not in answer["display"]
        assert "handoff_proof" not in answer
    if failure in {"missing-parent", "incomplete-image"}:
        assert service.view("native-1")["execution"] == "unknown"
        assert "result" not in service.view("native-1")
