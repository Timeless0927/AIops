"""Controlled native history; real Chat receipts, identities, attachments and SQLite."""

import copy

from aiops.contracts.dsh import decode_cursor, encode_cursor
from apps.aiops_k8s_gateway.chat_handoffs import ChatHandoffs
from apps.aiops_k8s_gateway.chat_scope import freeze_chat_scope
from dsh_investigation_fixtures import setup
from test_gateway_dsh_messages import NativeTransport, core, message


class HandoffNative(NativeTransport):
    def __init__(self):
        super().__init__()
        self.events = []
        self.after_read = None
        self.fail_history = False

    def submit(self, native_id, payload):
        receipt = super().submit(native_id, payload)
        seq = len(self.events) * 2
        proof = {"input_id": payload["operation_id"], "model_revision": self.revision,
                 "input_seq": seq + 1, "turn_start_seq": seq, "turn_end_seq": seq + 4}
        self.events.extend([
            {"seq": seq + 1, "type": "input", "time": "2026-10-29T00:00:00Z",
             "display": {"summary": "User message", "text": payload["content"], "input_id": payload["operation_id"]},
             "handoff_proof": proof},
            {"seq": seq + 3, "type": "answer", "time": "2026-10-29T00:00:00Z",
             "display": {"summary": "Answer", "text": "待核实的回答", "input_id": payload["operation_id"]},
             "handoff_proof": proof},
        ])
        return receipt

    def history(self, native_id, *, after=None, limit=50, **_kwargs):
        assert not self.fail_history, "A committed replay must not depend on native reads"
        seq = decode_cursor(after, native_id=native_id, runtime_epoch=self.epoch)["seq"] if after else -1
        remaining = [copy.deepcopy(event) for event in self.events if event["seq"] > seq]
        events = remaining[:limit]
        page = {"native_id": native_id, "events": events, "has_more": len(remaining) > limit,
                "next_cursor": encode_cursor(native_id, self.epoch, events[-1]["seq"]) if len(remaining) > limit else None}
        if self.after_read:
            action, self.after_read = self.after_read, None
            action()
        return page


def handoff_state(tmp_path, *, answer="待核实的回答", source_target=False):
    state, incidents, investigation, execution = setup(tmp_path)
    native = HandoffNative()
    chat, chats, files, _ = core(state, native)
    session = state.session()
    chat_id = chats.create(session.actor.actor_id, engine="dsh", idempotency_key="source")["id"]
    if source_target:
        from test_gateway_dsh_chat import start
        receipt, _ = chat.submit_input(session, chat_id, start(state.target_id), request_id="source")
    else:
        receipt, _ = chat.submit_input(session, chat_id, message(content="发布后异常"), request_id="source")
    native.events[-1]["display"]["text"] = answer
    handoffs = ChatHandoffs(state.database, clock=lambda: state.now[0], native_chat=chat, attachments=files)
    selection = chat.history(session, chat_id, request_id="preview")["events"]
    refs = [event["handoff"] for event in selection]
    return state, incidents, investigation, execution, chat, chats, files, native, session, chat_id, handoffs, refs


def new_target(state):
    return {"problem_summary": "发布后服务异常", "frozen_scope": freeze_chat_scope(
        {"cluster_id": "cluster-test", "deployment_target_id": state.target_id},
        workspace=state.catalog.list_for_actor(team_ids={state.team_id}, connector_status=state.enrollments.public_status()))}


def transfer(env, *, key="handoff", refs=None, **target):
    state, _, _, _, _, _, _, _, session, chat_id, handoffs, selection = env
    return handoffs.execute_native(session=session, session_id=chat_id, native_selection=refs or selection,
                                   idempotency_key=key, request_id="handoff-request", **(target or new_target(state)))


def counts(state):
    tables = ("chat_handoffs", "chat_handoff_attachments", "incidents", "investigations", "investigation_events",
              "dsh_investigations", "dsh_investigation_inputs", "diagnosis_requests", "connector_commands",
              "kubernetes_phase_approvals", "kubernetes_execution_grants")
    with state.database.connect() as conn:
        existing = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        return {
            table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in tables if table in existing
        }
