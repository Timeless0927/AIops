"""Native query projection associates one operation and one frozen fact snapshot."""

import json
from pathlib import Path
import subprocess

from apps.aiops_dsh_runtime.service import RuntimeService
from test_dsh_runtime_service import Adapter, DIGEST


def test_runtime_public_view_preserves_native_operation_and_terminal_proof():
    adapter = Adapter()
    adapter.execution, adapter.seq = "completed", 15
    adapter.projection = {
        "capacity_class": "interactive", "input_runtime_epoch": "original", "input_profile_digest": DIGEST,
        "model_revision": "frozen-model", "input_operation_id": "current-input",
        "input_seq": 10, "turn_start_seq": 9, "turn_end_seq": 15,
        "result": {"text": "structured answer", "fact_refs": ["current-fact"]},
    }
    view = RuntimeService(adapter, verify_profile=lambda: DIGEST).view("native-1")
    assert {key: view[key] for key in ("input_operation_id", "input_seq", "turn_start_seq", "turn_end_seq", "model_revision")} == {
        "input_operation_id": "current-input", "input_seq": 10, "turn_start_seq": 9, "turn_end_seq": 15, "model_revision": "frozen-model"}
    assert adapter.dispatched == []


def test_official_history_adapter_never_accumulates_previous_input_fact_refs(tmp_path):
    script = tmp_path / "input-snapshot-projection.mjs"
    script.write_text(r"""
import { promises as fs } from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
const plugin = await import(pathToFileURL(process.argv[2]).href)
const requestDir = process.argv[3]
await fs.mkdir(requestDir)
const text = value => [{type:'text',text:JSON.stringify(value)}]
const events = [
  {seq:0,type:'turn/start',data:{}},
  {seq:1,type:'user/message',data:{source:{kind:'user'},content:text({aiops_input_v1:true,
    operation_id:'old-input',model_revision:'same-model',facts:[{fact_id:'old-fact'}]})}},
  {seq:2,type:'assistant/message',data:{message:{content:[{type:'text',text:'old answer'}]}}},
  {seq:3,type:'turn/end',data:{reason:{kind:'completed'}}},
  {seq:4,type:'turn/start',data:{}},
  {seq:5,type:'user/message',data:{source:{kind:'user'},content:text({aiops_input_v1:true,
    operation_id:'current-input',model_revision:'same-model',facts:[{fact_id:'current-fact'}]})}},
  {seq:6,type:'assistant/message',data:{message:{content:[{type:'text',text:'current answer'}]}}},
  {seq:7,type:'turn/end',data:{reason:{kind:'completed'}}},
]
let dispose
const originalWrite = process.stdout.write.bind(process.stdout)
let receive
const got = new Promise(resolve => { receive = resolve })
process.stdout.write = value => { receive(JSON.parse(value)); return true }
plugin.apply({
  sessionQuery:{readSession:async()=>({session:{id:'native-1'},events})},
  effect:callback=>{dispose=callback()},
},{requestDir})
await fs.writeFile(path.join(requestDir,'request-0123456789abcdef0123456789abcdef.json'),JSON.stringify({
  requestId:'0123456789abcdef0123456789abcdef',sessionId:'native-1',kind:'view',afterSeq:-1,limit:50,eventSeq:null,
}))
const timeout = setTimeout(()=>receive({timeout:true}),2000)
const result = await got
clearTimeout(timeout)
dispose?.()
process.stdout.write=originalWrite
originalWrite(JSON.stringify(result))
""")
    completed = subprocess.run(["node", str(script),
        str(Path("apps/aiops_dsh_runtime/native_history_query.js").resolve()), str(tmp_path / "requests")],
        check=True, capture_output=True, text=True, timeout=5)
    result = json.loads(completed.stdout)["params"]["result"]
    assert result["input_operation_id"] == "current-input" and result["model_revision"] == "same-model"
    assert result["input_seq"] == 5 and result["turn_start_seq"] == 4 and result["turn_end_seq"] == 7
    assert result["result"] == {"text": "current answer", "fact_refs": ["current-fact"]}
