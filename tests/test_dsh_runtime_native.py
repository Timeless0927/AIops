"""Real published SDK/Host/query integration; deterministic loopback model."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time

import pytest

from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshSdkAdapter


@pytest.fixture
def native_runtime(tmp_path):
    pytest.importorskip("deepseek_harness")
    calls = []
    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(data)
            if 'NATIVE_FAILURE_FIXTURE' in json.dumps(data):
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(b'{"type":"error","error":{"type":"invalid_request_error","message":"intentional fixture failure"}}')
                self.close_connection = True
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            def event(name, body):
                self.wfile.write((f"event: {name}\ndata: " + json.dumps(body) + "\n\n").encode())
                self.wfile.flush()
            event("message_start", {"type": "message_start", "message": {
                "id": "fixture", "type": "message", "role": "assistant", "content": [],
                "model": data["model"], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 0},
            }})
            event("content_block_start", {"type": "content_block_start", "index": 0,
                                          "content_block": {"type": "text", "text": ""}})
            event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                          "delta": {"type": "text_delta", "text": "NATIVE_FIXTURE: deployment available."}})
            event("content_block_stop", {"type": "content_block_stop", "index": 0})
            event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                    "usage": {"output_tokens": 10}})
            event("message_stop", {"type": "message_stop"})
            self.close_connection = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    config = DshRuntimeConfig(
        dsh_home=tmp_path / "dsh", workspace=tmp_path, runtime_dir=tmp_path / "bridge",
        base_url=f"http://127.0.0.1:{server.server_port}", api_key="synthetic-fixture-key",
        request_timeout_seconds=20,
        extra_patches=(Path(__file__).resolve().parents[1] / "apps/aiops_dsh_runtime/readonly.patch.yml",),
    )
    native_root = NativeRoot.acquire(config.dsh_home)
    runtime = DshSdkAdapter(config, lease=native_root.lease())
    try:
        yield runtime, config, calls
    finally:
        runtime.close()
        assert native_root.close()
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_real_host_query_has_no_prompt_and_survives_restart(native_runtime):
    runtime, config, calls = native_runtime
    runtime.start()
    runtime.dispatch("native-fixture", json.dumps({"aiops_input_v1": True, "content": "Analyze facts", "facts": []}), action="start")
    runtime.wait("native-fixture")
    assert len(calls) == 1
    view = runtime.query("native-fixture")
    assert view["execution"] == "completed"
    assert view["result"]["text"].startswith("NATIVE_FIXTURE")
    page = runtime.query("native-fixture", kind="history", limit=2)
    assert len(page["events"]) == 2 and page["has_more"] is True
    next_page = runtime.query("native-fixture", kind="history", after_seq=page["next_seq"], limit=2)
    assert next_page["events"][0]["seq"] > page["events"][-1]["seq"]
    target = next(e["seq"] for e in runtime.query("native-fixture", kind="history", limit=100)["events"] if e["type"] == "answer")
    trace = runtime.query("native-fixture", kind="trace", event_seq=target)
    assert trace["nodes"][0]["seq"] == target
    assert len(calls) == 1
    runtime.close()
    cold = DshSdkAdapter(config, lease=runtime.lease.root.lease())
    try:
        cold.start()
        before = {p: p.read_bytes() for p in Path(config.dsh_home).rglob("*.jsonl")}
        assert cold.query("native-fixture")["execution"] == "completed"
        assert {p: p.read_bytes() for p in before} == before
        assert len(calls) == 1
        cold.dispatch("native-fixture", "Explicit user continuation", action="continue")
        cold.wait("native-fixture")
        assert len(calls) == 2
    finally:
        cold.close()


def test_failed_new_turn_does_not_reuse_previous_answer(native_runtime):
    runtime, _config, calls = native_runtime
    runtime.start()
    runtime.dispatch('current-turn', json.dumps({'aiops_input_v1': True, 'operation_id': 'first',
                     'content': 'Analyze facts', 'facts': []}), action='start')
    runtime.wait('current-turn')
    first = runtime.query('current-turn')
    assert first['result']['text'].startswith('NATIVE_FIXTURE')
    runtime.dispatch('current-turn', json.dumps({'aiops_input_v1': True, 'operation_id': 'second',
                     'content': 'NATIVE_FAILURE_FIXTURE', 'facts': []}), action='continue')
    runtime.wait('current-turn')
    current = runtime.query('current-turn')
    assert current['execution'] == 'failed'
    assert 'result' not in current
    assert current['input_operation_id'] == 'second'
    assert current['turn_start_seq'] > first['last_seq']
    assert current['turn_end_seq'] > current['input_seq'] > first['last_seq']
    assert len(calls) == 2
    history = runtime.query('current-turn', kind='history', limit=100)
    assert any(e['type'] == 'answer' for e in history['events'])
