"""Real Node plugin + transient IPC with controlled official sessionQuery snapshots."""
import copy
import hashlib
import json
from pathlib import Path
import queue
import subprocess
import threading
from types import SimpleNamespace

import pytest

from aiops.contracts.dsh import canonical_json
from aiops.contracts.dsh_change_planning import MAX_PLANNING_OUTPUT_BYTES, planning_digest
from apps.aiops_dsh_runtime.native_history import NativeHistoryBridge, NativeHistoryError
from apps.aiops_dsh_runtime.service import RuntimeService
from test_dsh_runtime_change_planning_service import PROFILE, planning_input

NODE = 'node'
PROBE = r'''
import { promises as fs } from 'node:fs'
import { pathToFileURL } from 'node:url'
const plugin = await import(pathToFileURL(process.argv[2]).href)
const [requestDir, fixturePath] = process.argv.slice(3)
let dispose
plugin.apply({
  sessionQuery: {
    readSession: async sessionId => {
      const value = JSON.parse(await fs.readFile(fixturePath, 'utf8'))
      if (value.error) throw Object.assign(new Error('controlled failure'), {code: value.error})
      const snapshot = value[sessionId]
      if (!snapshot) throw Object.assign(new Error('missing'), {code: 'SESSION_QUERY_SESSION_NOT_FOUND'})
      return snapshot
    },
    traceEvent: async ({sessionId, seq}) => {
      const snapshot = JSON.parse(await fs.readFile(fixturePath, 'utf8'))[sessionId]
      return {target: snapshot.traceTarget ?? {sessionId, seq, type: snapshot.events[seq]?.type}, sourceEventSeqs: []}
    },
  },
  effect: callback => {dispose = callback()},
}, {requestDir, sessionsRoot: process.argv[5]})
process.on('SIGTERM', () => {dispose?.(); process.exit(0)})
'''


class HistoryHost:
    alive = True
    active_model_revision = 'revision-1'

    def __init__(self, root):
        root.mkdir(parents=True, exist_ok=True)
        self.bridge = NativeHistoryBridge(root / 'ipc')
        self.bridge.prepare()
        self.path = root / 'controlled-snapshots.json'
        self.snapshots = {}
        self._write()
        script = root / 'official-query-peer.mjs'
        script.write_text(PROBE)
        self.frames = queue.Queue()
        self.host = subprocess.Popen([NODE, str(script),
            str(Path('apps/aiops_dsh_runtime/native_history_query.js').resolve()),
            str(self.bridge.request_dir), str(self.path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8')
        self.reader = threading.Thread(target=self._receive, daemon=True)
        self.reader.start()
        self.prompts = []
        self.answer = '{"status":"needs_input","question":"Which target?"}'
        self.release = threading.Event()
        self._turn = None
        self._parent_result = None

    def _receive(self):
        for line in self.host.stdout:
            message = json.loads(line)
            self.frames.put(SimpleNamespace(method=message['method'], payload=message['params']))

    def _write(self):
        temporary = self.path.with_suffix('.tmp')
        temporary.write_bytes(canonical_json(self.snapshots))
        temporary.replace(self.path)

    def set_events(self, native_id, events, **extra):
        self.snapshots[native_id] = {'session': {'id': native_id, 'isSeeded': False}, 'inheritedEventCount': 0, 'events': events, **extra}
        self._write()

    def query(self, native_id, **kwargs):
        return self.bridge.query(self, native_id, timeout_seconds=2, **kwargs)

    def subscribe_notifications(self, predicate):
        peer = self
        class Subscription:
            def drain(self, receive):
                while True:
                    try:
                        frame = peer.frames.get_nowait()
                    except queue.Empty:
                        return
                    if predicate(frame):
                        receive(frame)
            def close(self):
                pass
        return Subscription()

    def dispatch(self, native_id, prompt, *, action):
        self._turn = (native_id, json.loads(prompt)['model_revision'])
        self._parent_result = None
        self.prompts.append((native_id, prompt, action))
        self.set_events(native_id, events_for(prompt, self.answer, completed=False))

    def wait(self, native_id):
        assert self.release.wait(2)
        prompt = next(prompt for identity, prompt, _ in self.prompts if identity == native_id)
        self.set_events(native_id, events_for(prompt, self.answer))
        # Controlled parent completion is separate from the Node history proof.
        self._parent_result = {'reason': None}

    def provider_result(self, native_id, revision):
        if self._turn == (native_id, revision) and revision == self.active_model_revision:
            return self._parent_result
        return None

    def close(self):
        self.release.set()
        self.host.terminate()
        self.host.wait(3)
        self.reader.join(1)
        assert self.host.stderr.read() == ''
        self.host.stdout.close()
        self.host.stderr.close()
        self.bridge.close()


@pytest.fixture
def host(tmp_path):
    peer = HistoryHost(tmp_path)
    try:
        yield peer
    finally:
        peer.close()


def events_for(prompt=None, answer='exact answer', *, completed=True):
    if prompt is None:
        value = planning_input(SimpleNamespace(runtime_epoch='original-epoch'))
        prompt = canonical_json({'aiops_input_v1': True, **value}).decode()
    events = [
        {'type': 'turn/start', 'data': {'turn': 1}},
        {'type': 'user/message', 'data': {'source': {'kind': 'user'},
            'content': [{'type': 'text', 'text': prompt}]}},
        {'type': 'step/start', 'data': {}},
        {'type': 'assistant/message', 'data': {'message': {'content': [
            {'type': 'reasoning', 'text': 'private chain of thought'},
            {'type': 'text', 'text': answer[:len(answer)//2]},
            {'type': 'text', 'text': answer[len(answer)//2:]}]}}},
        {'type': 'step/end', 'data': {}},
        {'type': 'turn/end', 'data': {'turn': 1, 'reason': {'kind': 'completed'}}},
    ]
    if not completed:
        events = events[:3]
    return [{**event, 'seq': index, 'time': '2026-10-29T12:00:00Z'} for index, event in enumerate(events)]


def read(host, events, **extra):
    host.set_events('native-1', events, **extra)
    return RuntimeService(host, verify_profile=lambda: PROFILE).change_plan_result('native-1')


def test_precise_result_preserves_paths_base64_tokens_blocks_utf8_and_actual_input_digest(host):
    text = '{"payload":"' + str(host.bridge.request_dir) + '/' + 'A' * 100 + '{{secure-input:provided}}中😀"}'
    result = read(host, events_for(answer=text))
    assert result['output'] == {'text': text, 'sha256': hashlib.sha256(text.encode()).hexdigest(),
                                'utf8_bytes': len(text.encode())}
    assert result['input_profile_digest'] == PROFILE and result['input_runtime_epoch'] == 'original-epoch'
    value = planning_input(SimpleNamespace(runtime_epoch='original-epoch'))
    assert result['input_digest'] == planning_digest(value['planning'])
    assert result['execution'] == 'completed' and result['tool_activity'] == 'none'
    # Existing history keeps its safe display projection and never exposes the envelope.
    history = RuntimeService(host, verify_profile=lambda: PROFILE).history('native-1')
    assert history['events'][1]['display']['summary'] == 'User input accepted'
    assert 'text' not in history['events'][1]['display']
    answer = next(e for e in history['events'] if e['type'] == 'answer')
    assert answer['display']['text'] == 'Content omitted: internal attachment path or image encoding.'
    assert list(host.bridge.request_dir.iterdir()) == []


@pytest.mark.parametrize('case', ['chat', 'investigation', 'digest', 'duplicate_key', 'nonfinite', 'missing_profile',
    'multi_input', 'multi_turn', 'no_start', 'no_end', 'tool_call', 'tool_result', 'nontext', 'multi_result',
    'no_result', 'sequence_gap', 'wrong_session', 'ref_mismatch', 'invalid_unicode'])
def test_ambiguous_untrusted_or_tool_native_history_never_exports_exact_output(host, case):
    events = events_for()
    envelope = json.loads(events[1]['data']['content'][0]['text'])
    if case in {'chat', 'investigation'}:
        envelope['purpose'] = case
    elif case == 'digest':
        envelope['planning']['context'] = 'content A with digest B'
    elif case == 'duplicate_key':
        raw = canonical_json(envelope).decode()
        events[1]['data']['content'][0]['text'] = raw[:-1] + ',"purpose":"change_plan"}'
    elif case == 'nonfinite':
        envelope['planning']['facts']['incident']['number'] = float('nan')
    elif case == 'missing_profile':
        del envelope['profile_digest']
    elif case == 'multi_input':
        events.insert(2, copy.deepcopy(events[1]))
    elif case == 'multi_turn':
        events += copy.deepcopy(events)
    elif case == 'no_start':
        del events[0]
    elif case == 'no_end':
        events.pop()
    elif case in {'tool_call', 'tool_result'}:
        events.insert(3, {'type': 'tool/call' if case == 'tool_call' else 'tool/result', 'data': {}})
    elif case == 'nontext':
        events[3]['data']['message']['content'].append({'type': 'image', 'data': 'private'})
    elif case == 'multi_result':
        events.insert(4, copy.deepcopy(events[3]))
    elif case == 'no_result':
        del events[3]
    elif case == 'wrong_session':
        events[3]['sessionId'] = 'another-native-id'
    elif case == 'invalid_unicode':
        events[3]['data']['message']['content'] = [{'type': 'text', 'text': '\ud800'}]
    if case in {'chat', 'investigation', 'digest', 'missing_profile'}:
        events[1]['data']['content'][0]['text'] = canonical_json(envelope).decode()
    if case == 'nonfinite':
        events[1]['data']['content'][0]['text'] = json.dumps(envelope)
    for index, event in enumerate(events):
        event['seq'] = index
    if case == 'sequence_gap':
        events[3]['seq'] = 30
    extra = {'traceTarget': {'sessionId': 'other-native', 'seq': 1}} if case == 'ref_mismatch' else {}
    if case == 'invalid_unicode':
        # Test fixture serialization must preserve the invalid native code unit.
        host.snapshots['native-1'] = {'session': {'id': 'native-1'}, 'events': events}
        host.path.write_text(json.dumps(host.snapshots))
        result = RuntimeService(host, verify_profile=lambda: PROFILE).change_plan_result('native-1')
    else:
        result = read(host, events, **extra)
    assert result['output'] is None
    if case not in {'no_end'}:
        assert result['error_code'] is not None
    if case in {'tool_call', 'tool_result'}:
        assert result['tool_activity'] == 'present'
    if case in {'chat', 'investigation', 'missing_profile', 'digest', 'duplicate_key', 'nonfinite'}:
        assert result['input_digest'] is None


@pytest.mark.parametrize('byte_count', [MAX_PLANNING_OUTPUT_BYTES, MAX_PLANNING_OUTPUT_BYTES + 1])
def test_exact_utf8_boundary_and_overflow_are_settled_without_raw_overflow(host, byte_count):
    text = '中' * (byte_count // 3) + 'x' * (byte_count % 3)
    result = read(host, events_for(answer=text))
    assert result['execution'] == 'completed' and result['turn_end_seq'] > result['input_seq']
    if byte_count == MAX_PLANNING_OUTPUT_BYTES:
        assert result['output']['text'] == text
        assert result['output']['utf8_bytes'] == byte_count
    else:
        assert result['output'] is None and result['error_code'] == 'planning_result_too_large'


def test_actual_canonical_digest_handles_python_json_numbers_and_unicode_key_order(host):
    value = planning_input(SimpleNamespace(runtime_epoch='original-epoch'))
    value['planning']['facts']['incident'] = {'floats': [1.0, -0.0, 1e-7, 1e20],
        'large': 9007199254740993, '\ue000': 'private', '😀': 'astral'}
    value['input_digest'] = planning_digest(value['planning'])
    prompt = canonical_json({'aiops_input_v1': True, **value}).decode()
    result = read(host, events_for(prompt))
    assert result['output']['text'] == 'exact answer'
    assert result['input_digest'] == value['input_digest']


def test_planning_error_code_survives_bridge_allowlist(host):
    host.snapshots = {'error': 'planning_result_too_large'}
    host._write()
    with pytest.raises(NativeHistoryError) as error:
        host.query('native-1', kind='change_plan')
    assert error.value.code == 'planning_result_too_large'


def test_official_fresh_inbox_and_runtime_context_keep_one_platform_input(host):
    events = events_for()
    events.insert(0, {'type': 'agent/inbox/spliced', 'data': {'target': 'next-turn', 'start': 0, 'inserted': []}})
    events.insert(3, {'type': 'user/message', 'data': {'role': 'user', 'source': {
        'kind': 'runtime-context', 'form': 'snapshot', 'sections': [
            {'name': 'working-directory:current', 'text': 'PRIVATE_NATIVE_WORKDIR'},
            {'name': 'sandbox:policy', 'text': 'PRIVATE_NATIVE_POLICY'}]},
        'content': [{'type': 'text', 'text': 'PRIVATE_NATIVE_CONTEXT'}]}})
    for index, event in enumerate(events):
        event['seq'] = index
    result = read(host, events)
    assert result['output']['text'] == 'exact answer'
    assert result['input_seq'] == 2 and result['turn_start_seq'] == 1
    assert 'PRIVATE_NATIVE' not in json.dumps(result)
    for change in ('unknown_source', 'second_user', 'unknown_section', 'parent', 'seeded', 'inherited', 'turn_ref'):
        mutated = copy.deepcopy(events)
        extra = {}
        if change == 'unknown_source':
            mutated[3]['data']['source']['kind'] = 'unknown'
        elif change == 'second_user':
            mutated[3]['data']['source'] = {'kind': 'user'}
        elif change == 'unknown_section':
            mutated[3]['data']['source']['sections'][0]['name'] = 'other-context'
        elif change == 'parent':
            extra['session'] = {'id': 'native-1', 'isSeeded': False, 'parentSession': 'other'}
        elif change == 'seeded':
            extra['session'] = {'id': 'native-1', 'isSeeded': True}
        elif change == 'inherited':
            extra['inheritedEventCount'] = 1
        else:
            mutated[-1]['data']['turn'] = 2
        refused = read(host, mutated, **extra)
        assert refused['execution'] == 'unknown' and refused['output'] is None, change


@pytest.mark.parametrize('reason,execution', [('error', 'failed'), ('unknown-error-kind', 'unknown')])
def test_official_error_terminal_is_bounded_without_requiring_context_or_exporting_error(host, reason, execution):
    events = events_for(answer='PRIVATE_PARTIAL_ASSISTANT')
    events[-1]['data']['reason'] = {'kind': reason, 'error': {'message': 'PRIVATE_PROVIDER_ERROR'}}
    result = read(host, events)
    assert result['execution'] == execution and result['output'] is None
    assert result['error_code'] == ('native_failed' if reason == 'error' else 'invalid_planning_history')
    assert 'PRIVATE_' not in json.dumps(result)
