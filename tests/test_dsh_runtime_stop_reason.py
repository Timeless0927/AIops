"""Production plugin/query/view over synthetic events; no native/model execution."""
import json
from pathlib import Path
import subprocess

import pytest
import yaml

from aiops.contracts.dsh import validate
from apps.aiops_dsh_runtime.service import RuntimeService
from test_dsh_runtime_change_planning_projection import HistoryHost, NODE
from test_dsh_runtime_service import Adapter, DIGEST
from test_dsh_tool_proxy_lifecycle import bridge


def turn(reason, number=1):
    return [
        {"type": "turn/start", "data": {"turn": number}},
        {"type": "user/message", "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": json.dumps({
            "aiops_input_v1": True, "operation_id": "input-1", "model_revision": "revision-1"})}]}},
        {"type": "assistant/message", "data": {"message": {"content": [{"type": "text", "text": "CONTEXT_WINDOW_EXCEEDED max-tokens blocked"}]}}},
        {"type": "turn/end", "data": {"turn": number, "reason": reason}},
    ]


def publish(host, events):
    host.set_events("native-1", [{**event, "seq": seq, "time": 0} for seq, event in enumerate(events)])


@pytest.mark.parametrize("reason,expected,execution", [
    ({"kind": "blocked"}, "blocked", "failed"),
    ({"kind": "max-tokens"}, "max_tokens", "failed"),
    ({"kind": "error", "error": {"code": "CONTEXT_WINDOW_EXCEEDED", "message": "opaque"}}, "context_window_exceeded", "failed"),
    ({"kind": "error", "error": {"code": "UNKNOWN", "message": "CONTEXT_WINDOW_EXCEEDED"}}, None, "failed"),
    ({"kind": "error", "error": {"code": "context_window_exceeded"}}, None, "failed"),
    ({"kind": "error", "code": "CONTEXT_WINDOW_EXCEEDED"}, None, "failed"),
    ({"kind": "error"}, None, "failed"),
    ({"kind": "max_tokens"}, None, "failed"),
    ({"kind": "completed"}, None, "completed"),
])
def test_persistent_event_query_and_runtime_view(reason, expected, execution, tmp_path):
    host = HistoryHost(tmp_path / "host")
    service = RuntimeService(host, verify_profile=lambda: DIGEST)
    try:
        publish(host, turn(reason))
        query = host.query("native-1")
        assert (query["execution"], query["stop_reason"]) == (execution, expected)
        view = service.view("native-1")
        validate("DshRuntimeView", view)
        assert (view["execution"], view["stop_reason"]) == (execution, expected)
        assert host.prompts == []
    finally:
        service.close()


def test_queued_input_open_turn_and_new_terminal_never_reuse_old_reason(tmp_path):
    host = HistoryHost(tmp_path / "host")
    service = RuntimeService(host, verify_profile=lambda: DIGEST)
    old = turn({"kind": "blocked"})
    try:
        for events, execution, reason in [
            (old, "failed", "blocked"),
            (old + turn({"kind": "completed"}, 2)[1:2], "unknown", None),
            (old + turn({"kind": "completed"}, 2)[:2], "running", None),
            (old + turn({"kind": "completed"}, 2), "completed", None),
        ]:
            publish(host, events)
            view = service.view("native-1")
            assert (view["execution"], view["stop_reason"]) == (execution, reason)
        mismatch = turn({"kind": "blocked"})
        mismatch[-1]["data"]["turn"] = 2
        publish(host, mismatch)
        assert service.view("native-1")["stop_reason"] is None
    finally:
        service.close()


def test_unknown_runtime_delivery_hides_prior_stop_reason():
    adapter = Adapter()
    adapter.execution, adapter.seq = "unknown", 5
    adapter.projection = {"stop_reason": "blocked"}
    service = RuntimeService(adapter, verify_profile=lambda: DIGEST)
    try:
        assert service.view("native-1")["stop_reason"] is None
    finally:
        service.close()


def test_registered_pre_step_ceiling_and_actual_generated_patch(tmp_path):
    proxy, _, _ = bridge(tmp_path)
    try:
        patch = yaml.safe_load(proxy.patch().read_text())
        loop = next(item for item in patch if item.get("id") == "agent-loop")
        assert loop["config"] == {"maxParallelToolCalls": 2}
    finally:
        proxy.detach()
    script = r"""
import {readFileSync} from 'node:fs'; import {pathToFileURL} from 'node:url';
const {context}=await import(pathToFileURL(process.argv[2])), host=context('root');
const {apply}=await import('data:text/javascript;base64,'+Buffer.from(readFileSync(process.argv[1],'utf8')).toString('base64'));
apply(host.ctx,{responseDir:process.argv[3],bindingPath:process.argv[3]+'/absent'});
const listeners=[...host.listeners.get('agent/pre-step')];
async function step(turn,step){let next=async()=>({kind:'enter',messages:['input']});
 for(const cb of [...listeners].reverse()){const tail=next;next=()=>cb({agent:host.agent,turn,step,signal:new AbortController().signal},tail)}return next()}
const decisions=[];for(const [turn,n] of [[1,1],[1,40],[1,41],[2,1]])decisions.push(await step(turn,n));
host.dispose();process.stdout.write(JSON.stringify(decisions));
"""
    result = subprocess.run([NODE, "--input-type=module", "-e", script,
        str(Path("apps/aiops_dsh_runtime/tool_proxy.js").resolve()),
        str(Path("tests/fixtures/dsh_tool_context.mjs").resolve()), str(tmp_path)],
        capture_output=True, text=True, check=True, timeout=5)
    assert json.loads(result.stdout) == [
        {"kind": "enter", "messages": ["input"]}, {"kind": "enter", "messages": ["input"]},
        {"kind": "reject"}, {"kind": "enter", "messages": ["input"]}]


def test_official_inbox_splice_replacement_cancellation_and_claim_lifecycle(tmp_path):
    host = HistoryHost(tmp_path / "host")
    service = RuntimeService(host, verify_profile=lambda: DIGEST)
    old = turn({"kind": "blocked"})
    def message(identity):
        return {"id": identity, "role": "user", "source": {"kind": "user"}, "content": [
            {"type": "text", "text": json.dumps({"aiops_input_v1": True, "operation_id": identity,
                                                 "model_revision": "revision-1"})}]}
    def splice(target, start, inserted=(), removed=0, canceled=False):
        return {"type": "agent/inbox/spliced", "data": {"target": target, "start": start,
            "inserted": [message(identity) for identity in inserted],
            **({"removedCount": removed} if removed else {}), **({"outcome": "canceled"} if canceled else {})}}
    def check(events, execution, reason, operation, start, end):
        publish(host, events)
        view = service.view("native-1")
        assert (view["execution"], view["stop_reason"], view["input_operation_id"],
                view["turn_start_seq"], view["turn_end_seq"]) == (execution, reason, operation, start, end)
        return view
    try:
        journal = old + [splice("next-turn", 0, ["a", "b"])]
        check(journal, "unknown", None, "b", -1, -1)
        journal += [splice("next-turn", 1, removed=1, canceled=True)]
        check(journal, "unknown", None, "a", -1, -1)
        journal += [splice("next-turn", 0, ["c"], removed=1, canceled=True)]
        check(journal, "unknown", None, "c", -1, -1)
        journal += [splice("next-turn", 0, removed=1, canceled=True)]
        check(journal, "failed", "blocked", "input-1", 0, 3)
        # Official claim removes pending input after turn/start, before pre-step.
        # A rejection there has no user/message; the claimed envelope still
        # identifies exactly which input owns the new blocked terminal.
        queued = old + [splice("next-turn", 0, ["claimed"])]
        started = queued + [{"type": "turn/start", "data": {"turn": 2}}, splice("next-turn", 0, removed=1)]
        check(started, "running", None, "claimed", 5, -1)
        stopped = started + [{"type": "turn/end", "data": {"turn": 2, "reason": {"kind": "blocked"}}}]
        view = check(stopped, "failed", "blocked", "claimed", 5, 7)
        assert view["input_seq"] == 4 and "result" not in view
        # Entered user/message supersedes the enqueue sequence. A next-step
        # user input waits for its own claim rather than inheriting this turn.
        entered = started + [{"type": "user/message", "data": message("claimed")},
                             {"type": "turn/end", "data": {"turn": 2, "reason": {"kind": "max-tokens"}}}]
        assert check(entered, "failed", "max_tokens", "claimed", 5, 8)["input_seq"] == 7
        pending_step = entered + [splice("next-step", 0, ["next-step-input"])]
        check(pending_step, "unknown", None, "next-step-input", -1, -1)
        pending_step += [splice("next-step", 0, removed=1, canceled=True)]
        check(pending_step, "failed", "max_tokens", "claimed", 5, 8)
        assert host.prompts == []
    finally:
        service.close()
