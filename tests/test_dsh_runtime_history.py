from __future__ import annotations

import json
from pathlib import Path
import queue
from types import SimpleNamespace
import threading
import time

import pytest

from apps.aiops_dsh_runtime.native_history import HISTORY_NOTIFICATION, NativeHistoryBridge, NativeHistoryError


class IpcClient:
    """File-IPC peer that behaves like a Host; does not inspect Python closures."""
    def __init__(self, directory, *, respond=True, result=None):
        self.directory, self.respond = directory, respond
        self.frames = queue.Queue()
        self.requests = []
        self.closed = False
        self.result = result or {"native_id": "native-1", "events": [], "has_more": False}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.host, daemon=True)
        self.thread.start()

    def host(self):
        while not self.stop.wait(0.005):
            paths = list(self.directory.glob("request-*.json"))
            if paths and not self.requests:
                request = json.loads(paths[0].read_text())
                self.requests.append(request)
                if self.respond:
                    for method, identifier in (("foreign.notice", request["requestId"]),
                                               (HISTORY_NOTIFICATION, "foreign-request"),
                                               (HISTORY_NOTIFICATION, request["requestId"])):
                        self.frames.put(SimpleNamespace(method=method, payload={
                            "requestId": identifier, "ok": True, "result": self.result,
                        }))

    def subscribe_notifications(self, predicate):
        peer = self
        class Subscription:
            def drain(self, receiver):
                while True:
                    try:
                        notification = peer.frames.get_nowait()
                    except queue.Empty:
                        return
                    if predicate(notification):
                        receiver(notification)
            def close(self):
                peer.closed = True
        return Subscription()

    def close(self):
        self.stop.set()
        self.thread.join(1)


def test_exact_query_parameters_and_ephemeral_ipc(tmp_path):
    bridge = NativeHistoryBridge(tmp_path)
    bridge.prepare()
    peer = IpcClient(bridge.request_dir)
    try:
        result = bridge.query(peer, "native-1", kind="trace", after_seq=9, limit=3,
                              event_seq=15, timeout_seconds=1)
        assert result == peer.result
        request = peer.requests[0]
        assert {k: v for k, v in request.items() if k != "requestId"} == {
            "sessionId": "native-1", "kind": "trace", "afterSeq": 9, "limit": 3, "eventSeq": 15,
        }
        assert list(bridge.request_dir.iterdir()) == []
        assert peer.closed
    finally:
        peer.close()


def test_timeout_cleans_request_without_resubmission(tmp_path):
    bridge = NativeHistoryBridge(tmp_path)
    bridge.prepare()
    peer = IpcClient(bridge.request_dir, respond=False)
    try:
        with pytest.raises(NativeHistoryError, match="timed out"):
            bridge.query(peer, "native-1", timeout_seconds=0.1)
        assert len(peer.requests) == 1
        assert list(bridge.request_dir.iterdir()) == []
        assert peer.closed
    finally:
        peer.close()


@pytest.mark.parametrize("case", ["valid", "exact_size", "error", "missing_package", "other_tool", "forged_answer", "mismatch",
                                  "later_block", "missing_revision", "bad_revision", "revision_newline", "oversized",
                                  "utf8_oversized", "no_is_error", "call_id_mismatch", "marker_false"])
def test_tool_result_fact_refs_require_native_result_package(tmp_path, case):
    from test_dsh_runtime_change_planning_projection import HistoryHost
    host = HistoryHost(tmp_path / "host")
    def turn(offset, fact_id, tool_id):
        package = {"aiops_tool_result_v1": True, "fact_id": tool_id, "fact": {"fact_id": tool_id, "tool_revision": "sensor_status@7"}}
        if case == "missing_revision": del package["fact"]["tool_revision"]
        if case == "bad_revision": package["fact"]["tool_revision"] = "sensor_status@0"
        if case == "revision_newline": package["fact"]["tool_revision"] += "\n"
        if case == "marker_false": package["aiops_tool_result_v1"] = False
        if case == "utf8_oversized": package["fact"]["data"] = "汉" * 22000
        text = json.dumps(package, ensure_ascii=False)
        if case in {"exact_size", "oversized"}: text += " " * (65536 - len(text.encode()) + (case == "oversized"))
        blocks = [{"type": "text", "text": text}]
        if case == "missing_package": blocks = [{"type": "text", "text": "tool finished"}]
        if case == "mismatch": package["fact"]["fact_id"] = "forged"; blocks[0]["text"] = json.dumps(package)
        if case == "later_block": blocks.insert(0, {"type": "text", "text": "prefix"})
        return [
            {"type": "turn/start", "data": {}},
            {"type": "user/message", "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": json.dumps({
                "aiops_input_v1": True, "operation_id": "input-" + str(offset), "facts": [{"fact_id": fact_id}]})}]}},
            {"type": "tool/call", "data": {"callId": "call_1", "name": "other" if case == "other_tool" else "sensor_status"}},
            {"type": "tool/result", "data": {"message": {"source": {"callId": "wrong" if case == "call_id_mismatch" else "call_1"},
                **({} if case == "no_is_error" else {"isError": case == "error"}), "content": blocks}}},
            {"type": "assistant/message", "data": {"message": {"content": [{"type": "text", "text": json.dumps(package) if case == "forged_answer" else "answer"}]}}},
            {"type": "turn/end", "data": {"reason": {"kind": "completed"}}},
        ]
    events = turn(0, "prefetch-old", "tool-old") + turn(6, "prefetch-new", "tool-new")
    if case == "forged_answer":
        events = [event for event in events if event["type"] != "tool/result"]
    events = [{**event, "seq": seq, "time": 0} for seq, event in enumerate(events)]
    try:
        host.set_events("native-1", events)
        view = host.query("native-1")
        page = host.query("native-1", kind="history", limit=100)
        answers = [event["display"]["fact_refs"] for event in page["events"] if event["type"] == "answer"]
        assert answers == [["prefetch-old", "tool-old"], ["prefetch-new", "tool-new"]] if case in {"valid", "exact_size"} else answers == [["prefetch-old"], ["prefetch-new"]]
        assert view["result"]["fact_refs"] == answers[-1]
        assert "tool-old" not in view["result"]["fact_refs"]
    finally:
        host.close()


@pytest.mark.parametrize("source,expected", [(None, []), ([1], []), ([2], ["tool-fact"]),
                                            ([999], []), ([], []), ([1, 2], [])])
def test_tool_result_uses_exact_call_sequence_when_call_ids_repeat(tmp_path, source, expected):
    from test_dsh_runtime_change_planning_projection import HistoryHost
    host = HistoryHost(tmp_path / "host")
    package = json.dumps({"aiops_tool_result_v1": True, "fact_id": "tool-fact", "fact": {"fact_id": "tool-fact", "tool_revision": "sensor_status@7"}})
    events = [
        {"type": "turn/start", "data": {}},
        {"type": "tool/call", "data": {"callId": "call_1", "name": "fs_read"}},
        {"type": "tool/call", "data": {"callId": "call_1", "name": "sensor_status"}},
        {"type": "tool/result", **({"sourceEventSeqs": source} if source is not None else {}),
         "data": {"message": {"source": {"callId": "call_1"}, "isError": False,
                              "content": [{"type": "text", "text": package}]}}},
        {"type": "assistant/message", "data": {"message": {"content": [{"type": "text", "text": "answer"}]}}},
        {"type": "turn/end", "data": {"reason": {"kind": "completed"}}},
    ]
    try:
        host.set_events("native-1", [{**event, "seq": seq, "time": 0} for seq, event in enumerate(events)])
        assert host.query("native-1")["result"]["fact_refs"] == expected
        answers = [event for event in host.query("native-1", kind="history", limit=100)["events"] if event["type"] == "answer"]
        assert answers[0]["display"]["fact_refs"] == expected
    finally:
        host.close()
