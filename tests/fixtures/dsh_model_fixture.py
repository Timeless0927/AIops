"""Deterministic OpenAI SSE model substitute; Kubernetes data is never invented.

Only local control files alter delay/error behavior. No prompt or auth value is logged.
Readiness uses the official native loop: readiness_probe, then exact nonce JSON.
"""
from __future__ import annotations

import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time

MARKER = 'LOCAL_I2_DETERMINISTIC_OPENAI_FIXTURE'
SENTINELS = ('I2_ENV_MUST_NOT_ENTER_MODEL', 'I2_ANNOTATION_MUST_NOT_ENTER_MODEL')

def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

def latest_platform_input(body):
    for message in reversed(body.get('messages', [])):
        if message.get('role') != 'user':
            continue
        content = message.get('content')
        if isinstance(content, list):
            content = ''.join(p.get('text', '') for p in content if p.get('type') == 'text')
        if not isinstance(content, str):
            continue
        try:
            parsed = json.loads(content)
        except ValueError:
            continue
        if isinstance(parsed, dict) and parsed.get('aiops_input_v1') is True:
            return parsed
    return None

def probe_response(body):
    decoder = json.JSONDecoder()
    probes = []
    for message in body.get('messages', []):
        if message.get('role') != 'user':
            continue
        content = message.get('content')
        if isinstance(content, list):
            content = ''.join(p.get('text', '') for p in content if p.get('type') == 'text')
        if not isinstance(content, str):
            continue
        for index, char in enumerate(content):
            if char != '{':
                continue
            try:
                value, _ = decoder.raw_decode(content[index:])
            except ValueError:
                continue
            if isinstance(value, dict) and value.get('aiops_model_probe_v1') is True:
                probes.append(value)
    if (len(probes) != 1 or set(probes[0]) != {'aiops_model_probe_v1', 'nonce'}
            or not isinstance(probes[0]['nonce'], str) or not 1 <= len(probes[0]['nonce']) <= 256
            ):
        raise ValueError('invalid_fixture_probe')
    nonce = probes[0]['nonce']
    tools = body.get('tools', [])
    if len(tools) != 1 or tools[0].get('type') != 'function' or tools[0].get('function', {}).get('name') != 'readiness_probe':
        raise ValueError('invalid_fixture_probe_tools')
    calls = {}
    for message in body['messages']:
        if message.get('role') == 'assistant':
            for call in message.get('tool_calls', []):
                function = call.get('function', {})
                if function.get('name') != 'readiness_probe':
                    raise ValueError('unexpected_probe_tool')
                try:
                    arguments = json.loads(function.get('arguments', ''))
                except (TypeError, ValueError):
                    raise ValueError('invalid_probe_tool_arguments')
                if arguments != {'nonce': nonce}:
                    raise ValueError('invalid_probe_tool_nonce')
                calls[call.get('id')] = call
        if message.get('role') == 'tool':
            if message.get('tool_call_id') not in calls:
                raise ValueError('unmatched_probe_tool_result')
            content = message.get('content')
            if isinstance(content, list):
                content = ''.join(p.get('text', '') for p in content if p.get('type') == 'text')
            try:
                result = json.loads(content)
            except (TypeError, ValueError):
                raise ValueError('invalid_probe_tool_result')
            if result != {'nonce': nonce}:
                raise ValueError('invalid_probe_tool_result_nonce')
            return {'role': 'assistant', 'content': canonical({'nonce': nonce})}, 'stop'
    if calls:
        raise ValueError('missing_probe_tool_result')
    return {'role': 'assistant', 'tool_calls': [{'index': 0, 'id': 'call_readiness_probe',
        'type': 'function', 'function': {'name': 'readiness_probe', 'arguments': canonical({'nonce': nonce})}}]}, 'tool_calls'

class FixtureState:
    def __init__(self, root):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.records = []
        log = root / 'requests.jsonl'
        if log.exists():
            self.records = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]

    def control(self):
        path = self.root / 'control.json'
        return json.loads(path.read_text()) if path.exists() else {}

    def append(self, record):
        with self.lock:
            record['seq'] = len(self.records) + 1
            self.records.append(record)
            with (self.root / 'requests.jsonl').open('a') as out:
                out.write(canonical(record) + '\n')
            return record['seq']

    def stats(self):
        with self.lock:
            return {'fixture': MARKER, 'count': len(self.records),
                    'business_count': sum(r['kind'] == 'business' for r in self.records),
                    'probe_count': sum(r['kind'] == 'probe' for r in self.records),
                    'requests': list(self.records)}

class Handler(BaseHTTPRequestHandler):
    server_version = 'AIOps-I2-Fixture'

    def json_reply(self, status, value):
        data = canonical(value).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == '/healthz':
            self.json_reply(200, {'fixture': MARKER, 'ready': True, 'external_model': False})
        elif self.path == '/stats':
            self.json_reply(200, self.server.state.stats())
        else:
            self.json_reply(404, {'error': {'code': 'not_found'}})

    def do_POST(self):
        if self.path != '/v1/chat/completions':
            self.json_reply(404, {'error': {'code': 'not_found'}})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 2 * 1024 * 1024:
                raise ValueError('invalid_size')
            raw = self.rfile.read(length)
            body = json.loads(raw)
            assert isinstance(body, dict) and isinstance(body.get('messages'), list)
            assert body.get('stream') is True
        except (ValueError, AssertionError):
            self.json_reply(400, {'error': {'code': 'invalid_fixture_request'}})
            return
        platform = latest_platform_input(body)
        facts = platform.get('facts', []) if platform else []
        seq = self.server.state.append({'kind': 'business' if platform else 'probe',
            'model': body.get('model'), 'path': self.path, 'stream': True,
            'messages_count': len(body['messages']), 'tools_count': len(body.get('tools', [])),
            'model_revision': platform.get('model_revision') if platform else None,
            'operation_id': platform.get('operation_id') if platform else None,
            'facts_digest': hashlib.sha256(canonical(facts).encode()).hexdigest(),
            'sentinel_leaked': any(s.encode() in raw for s in SENTINELS),
            'has_authorization': bool(self.headers.get('Authorization'))})
        control = self.server.state.control()
        if control.get('status') in (401, 429, 503):
            self.json_reply(control['status'], {'error': {'message': MARKER, 'type': 'fixture_error'}})
            return
        deadline = time.monotonic() + 90
        while platform and self.server.state.control().get('hold_business') and time.monotonic() < deadline:
            time.sleep(0.1)
        if time.monotonic() >= deadline:
            self.json_reply(503, {'error': {'message': 'fixture hold expired'}})
            return
        try:
            delta, finish = (({'role': 'assistant', 'content': MARKER + ': 已读取 Gateway 交付的真实 Kubernetes 有限事实；此回答由模型替身产生。'}, 'stop')
                             if platform else probe_response(body))
        except ValueError as exc:
            self.json_reply(503, {'error': {'code': str(exc)}})
            return
        chunks = [{'id': f'i2-{seq}', 'object': 'chat.completion.chunk', 'created': 1,
                   'model': body.get('model'), 'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}
                  for delta, finish in [(delta, None), ({}, finish)]]
        chunks[-1]['usage'] = {'prompt_tokens': 5, 'completion_tokens': 8, 'total_tokens': 13}
        data = (''.join('data: ' + canonical(chunk) + '\n\n' for chunk in chunks) + 'data: [DONE]\n\n').encode()
        try:
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args):
        pass

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=28090)
    parser.add_argument('--state', type=Path, required=True)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.state = FixtureState(args.state)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()

if __name__ == '__main__': main()
