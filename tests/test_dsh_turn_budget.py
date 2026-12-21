"""Per-input deadlines, real owner fences and neutral durable budget failures."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import http.client
import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryConflict, ImageDeliveryReceipts
from apps.aiops_dsh_runtime.lifecycle_budget import Deadline, DeadlineExpired
from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations
from apps.aiops_dsh_runtime.native_execution import NativeExecution
from test_dsh_native_execution import identity
from test_dsh_provider_observations import owners, reserve, freeze, durable_state
from test_dsh_model_transport import upstream, relay, revision, request


BUDGET = 'turn_budget_exhausted'


def budget_proof(owners, *, count=0, local=0, reason=None, **changes):
    ident = reserve(owners, 'budget')
    deliveries = owners[2]
    deliveries.mark_attempting(ident)
    deliveries.mark_accepted(ident)
    native = {'native_id': ident['native_id'], 'input_operation_id': ident['operation_id'],
        'model_revision': ident['model_revision'], 'input_profile_digest': ident['profile_digest'],
        'input_runtime_epoch': ident['runtime_epoch'], 'image_count': 0,
        'input_seq': 0, 'turn_start_seq': 1, 'turn_end_seq': 2,
        'execution': 'failed', 'stop_reason': BUDGET}
    parent = {'identity': ident, 'admitted': count, 'settled': count, 'pending': 0,
        'failed': local + int(reason is not None), 'local_cancelled': local,
        'reason_code': reason, 'admission_closed': True}
    native.update(changes.pop('native', {}))
    parent.update(changes)
    return ident, native, parent


@pytest.mark.parametrize('count,local', [(0, 0), (1, 1), (3, 2)])
def test_budget_failure_consumes_neutral_once_and_cold_fence_stays_required(owners, count, local):
    owner, _, deliveries, _, clock = owners
    ident, native, parent = budget_proof(owners, count=count, local=local)
    before = durable_state(owners)
    deliveries.freeze(ident['native_id'], ident['operation_id'], native,
        {'state': 'failed', 'error_code': BUDGET}, identity=ident, parent=parent)
    clock[0] += 100
    assert owner.record_input_result(deliveries, ident)
    assert owner.record_input_result(deliveries, ident)
    after = durable_state(owners)
    for table in ('model_provider_availability', 'model_provider_verifications', 'model_provider_failure_cutoffs'):
        assert after[table] == before[table]
    cold = ImageDeliveryReceipts(owner.db_path)
    assert cold.lookup_operation('budget')['provider_applied'] == 1
    assert cold.project(ident['native_id'], native)['state'] == 'unknown'
    assert cold.recover_pending()[0]['operation_id'] == 'budget'
    deliveries.mark_quiesced(ident, fenced=True)
    assert cold.project(ident['native_id'], native)['state'] == 'failed'
    assert cold.recover_pending() == []


@pytest.mark.parametrize('changes', [
    {'admission_closed': False}, {'pending': 1}, {'admitted': 1},
    {'native': {'execution': 'completed'}}, {'native': {'stop_reason': None}},
    {'native': {'turn_end_seq': 1}}, {'reason_code': 'timeout'},
])
def test_zero_requests_cannot_substitute_for_seal_terminal_or_exact_budget(owners, changes):
    ident, native, parent = budget_proof(owners, **changes)
    with pytest.raises(ImageDeliveryConflict):
        owners[2].freeze(ident['native_id'], ident['operation_id'], native,
            {'state': 'failed', 'error_code': BUDGET}, identity=ident, parent=parent)
    row = owners[2].lookup_operation('budget')
    assert row['parent_admitted'] is None and row['quiesced'] == row['provider_applied'] == 0


def test_real_failure_mixed_with_cancel_keeps_failure_frontier(owners):
    owner, _, deliveries, _, _ = owners
    other = reserve(owners, 'other')
    ident, native, parent = budget_proof(owners, count=2, local=1, reason='authentication_failed')
    deliveries.freeze(ident['native_id'], ident['operation_id'], native,
        {'state': 'failed', 'error_code': BUDGET}, identity=ident, parent=parent)
    assert owner.record_input_result(deliveries, ident)
    before = durable_state(owners)
    freeze(owners, other)
    assert owner.record_input_result(deliveries, other)
    assert durable_state(owners)['model_provider_availability'] == before['model_provider_availability']
    assert before['model_provider_failure_cutoffs']


@pytest.mark.parametrize('changes', [
    {'outcome': 'complete', 'error_code': None}, {'error_code': 'provider_unavailable'},
    {'parent_settled': 1}, {'provider_reason_code': 'timeout'},
])
def test_forward_check_permits_only_the_narrow_zero_failure(owners, changes):
    ident, native, parent = budget_proof(owners)
    deliveries = owners[2]
    deliveries.freeze(ident['native_id'], ident['operation_id'], native,
        {'state': 'failed', 'error_code': BUDGET}, identity=ident, parent=parent)
    with sqlite3.connect(deliveries.db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute('UPDATE runtime_input_delivery SET ' + ','.join(k+'=?' for k in changes), tuple(changes.values()))


@pytest.mark.parametrize('finish', ['complete', 'authentication_failed', 'pending'])
def test_transport_cancel_preserves_first_result_and_seals_new_admission(finish):
    entered, release = threading.Event(), threading.Event()
    results = []
    def stream(writer):
        entered.set()
        if finish == 'pending':
            release.wait(3)
        writer.write(b'data: [DONE]\n\n')
    with upstream(status=401 if finish == 'authentication_failed' else 200, stream=stream) as (port, calls):
        with relay(revision(port), on_result=results.append) as transport:
            with ThreadPoolExecutor(max_workers=1) as workers:
                future = workers.submit(request, transport)
                try:
                    if finish == 'pending':
                        assert entered.wait(1)
                    else:
                        future.result(timeout=2)
                        assert transport.wait_for_results(1)
                    transport.stop_turn()
                    assert transport.wait_for_results(1)
                    assert results == [{'complete': None, 'authentication_failed': 'authentication_failed',
                                        'pending': 'local_cancelled'}[finish]]
                    assert transport.sealed_results() == {'admission_closed': True, 'admitted': 1, 'pending': 0}
                    assert request(transport)[0] == 409
                    assert len(calls) == 1
                finally:
                    release.set()
                    with suppress(http.client.HTTPException, OSError):
                        future.result(timeout=2)


class Clock:
    def __init__(self):
        self.now = 0.0
        self.changed = threading.Condition()
    def __call__(self):
        return self.now
    def advance(self, value):
        with self.changed:
            self.now = value
            self.changed.notify_all()


class Timer:
    """Real owned worker, controllable only at the actual timer seam."""
    def __init__(self, clock, interval, callback):
        self.clock, self.end, self.callback = clock, clock() + interval, callback
        self.cancelled = False
        self.thread = threading.Thread(target=self.run, daemon=False)
    @property
    def daemon(self): return self.thread.daemon
    @daemon.setter
    def daemon(self, value): self.thread.daemon = value
    def run(self):
        with self.clock.changed:
            self.clock.changed.wait_for(lambda: self.cancelled or self.clock() >= self.end)
        if not self.cancelled: self.callback()
    def start(self): self.thread.start()
    def cancel(self):
        with self.clock.changed:
            self.cancelled = True
            self.clock.changed.notify_all()
    def join(self, seconds): self.thread.join(seconds)
    def is_alive(self): return self.thread.is_alive()


@pytest.mark.parametrize('stop_failure', [False, True])
def test_real_timer_stops_during_single_blocked_sdk_wait_and_never_steals_its_fence(stop_failure):
    clock, timers = Clock(), []
    operations = LifecycleOperations(clock=clock)
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
    waits, closes, controls, windows = [], [], [], []
    failure = OSError('parent cancellation failed')
    class Sdk:
        alive, quiesced, client = True, False, object()
        def start(self): pass
        def dispatch(self, *args, **kwargs): return 'ack'
        def wait(self, native_id, *, timeout_seconds):
            waits.append(timeout_seconds)
            entered.set()
            assert release.wait(3)
        def close(self): closes.append(self); self.quiesced = True
        def query(self, *args, **kwargs): return {}
    class Transport:
        def start(self): pass
        def close(self): pass
        def begin_turn(self, required, **kwargs): self.closed = False
        def seal_turn(self): self.closed = True
        def classify_stop(self): self.seal_turn()
        def stop_turn(self):
            deadline = operations.current_deadline()
            windows.append(('parent', deadline.expires_at, deadline.work_until))
            self.seal_turn()
            if stop_failure: raise failure
        def sealed_results(self): return {'admission_closed': self.closed, 'admitted': 0, 'pending': 0}
        def wait_for_results(self, **kwargs): return True
    class Proxy:
        def attach(self, client): pass
        def configure_turn(self, deadline, stop, ident): self.ident = ident
        def close_admission(self): pass
        def request_stop(self, reason):
            deadline = operations.current_deadline()
            windows.append(('cancel', deadline.expires_at, deadline.work_until))
            controls.append((self.ident, reason)); stopped.set()
        def detach(self): pass
    def timer(interval, callback):
        value = Timer(clock, interval, callback); timers.append(value); return value
    execution = NativeExecution(operations=operations, sdk_factory=lambda _: Sdk(),
        transport_factory=lambda *a, **kw: Transport(), tool_proxy=lambda _: Proxy(),
        check_open=lambda: None, check_available=lambda: None, timer_factory=timer)
    ident = identity()
    root = Deadline.after(920, reserve=20, clock=clock)
    errors = []
    def wait():
        try: execution.wait('native')
        except Exception as error: errors.append(error)
    observer = threading.Thread(target=wait)
    try:
        with operations.scope(root):
            execution.activate(SimpleNamespace(revision='revision', image_input_supported=False), None,
                lambda *a: None, lambda: None)
            execution.prepare_input(ident)
            execution.dispatch('native', 'input', action='start', execution_deadline=root)
        assert execution.parent_result(ident) is None
        observer.start(); assert entered.wait(1)
        clock.advance(600); assert stopped.wait(1)
        timers[0].join(1); assert not timers[0].is_alive()
        assert observer.is_alive() and waits == [900] and controls == [(ident, BUDGET)]
        assert sorted(windows) == [('cancel', 602, 602), ('parent', 602, 602)]
        parent = execution.parent_result(ident)
        assert parent['admission_closed'] and parent['admitted'] == parent['pending'] == 0
        clock.advance(900); observer.join(1)
        assert not observer.is_alive() and isinstance(errors[0], DeadlineExpired)
        clock.advance(920)
        with operations.scope(root.cleanup(), cleanup=True), pytest.raises(BaseExceptionGroup) as caught:
            execution.retire_input(ident)
        if stop_failure:
            assert caught.value.subgroup(lambda error: error is failure) is not None
        assert execution.has_inputs and closes == [] and waits == [900]
    finally:
        release.set(); clock.advance(921)
        observer.join(1)
        # A separate explicit teardown observes the original worker, never another wait.
        with operations.scope(Deadline.after(2, clock=time.monotonic), cleanup=True):
            operations.collect()
            execution.cleanup()
        assert all(not timer.is_alive() for timer in timers)
        assert operations.settle(Deadline.after(1))


@pytest.mark.parametrize('kind', ['interactive', 'alert'])
def test_native_completed_with_parent_failure_still_retains_original_slot(tmp_path, kind):
    from test_dsh_input_delivery import InputAdapter, admission_case, admission_input
    class Completed(InputAdapter):
        def wait(self, native_id):
            super().wait(native_id)
            self.native['execution'] = 'completed'
    adapter = Completed('revision-1')
    adapter.parent_failed = 1
    service, _, deliveries, _ = admission_case(tmp_path, adapter=adapter)
    try:
        from test_dsh_runtime_capacity import capacity_input
        value = capacity_input(service, kind)
        service.submit('native-1', value)
        adapter.release.set()
        assert not service.drain(.1)
        assert service.view('native-1')['execution'] == 'unknown'
        row = deliveries.lookup_operation(value['operation_id'])
        assert row['outcome'] == 'pending' and row['quiesced'] == 0
        assert service.snapshot()[kind]['occupied'] == 1 and len(adapter.calls) == 1
    finally:
        adapter.release.set(); service.close()


@pytest.mark.parametrize('elapsed,cleanup_fails,expected', [(160, False, 180), (900, False, 920), (160, True, 180)])
def test_admission_uses_one_independent_cleanup_tail_after_observation(tmp_path, elapsed, cleanup_fails, expected):
    from test_dsh_input_delivery import InputAdapter, admission_case, admission_input
    clock = Clock()
    operations = LifecycleOperations(clock=clock)
    observed = []
    ready = threading.Event()
    class Timed(InputAdapter):
        def __init__(self):
            super().__init__('revision-1'); self.operations = operations; self.observed = False
        def wait(self, native_id):
            super().wait(native_id)
            clock.advance(elapsed); self.observed = True; ready.set()
            if elapsed == 900: raise DeadlineExpired('single observed wait expired')
        def stop_input(self, identity):
            if self.observed:
                deadline = operations.current_deadline()
                observed.append((deadline.expires_at, deadline.work_until))
        def retire_input(self, identity):
            deadline = operations.current_deadline()
            observed.append((deadline.expires_at, deadline.work_until))
            if cleanup_fails:
                clock.advance(expected)
                raise DeadlineExpired('cleanup consumed its entire original tail')
            return super().retire_input(identity)
    adapter = Timed()
    service, _, _, _ = admission_case(tmp_path, adapter=adapter)
    try:
        service.submit('native-1', admission_input(service)); adapter.release.set()
        assert ready.wait(1)
        assert service.drain(.1) is (elapsed == 160 and not cleanup_fails)
        assert observed and set(observed) == {(expected, expected)}
    finally:
        adapter.observed = False; service.close()


@pytest.mark.parametrize('code', [BUDGET, 'step_budget_exhausted', 'native_timeout'])
def test_structured_native_reason_and_no_grant_chat_direct_consumer(tmp_path, code):
    from test_dsh_runtime_change_planning_projection import HistoryHost
    from test_dsh_runtime_stop_reason import turn, publish
    from test_gateway_dsh_tool_access import scene
    from test_gateway_dsh_chat import start
    host = HistoryHost(tmp_path / 'history')
    reason = ({'kind': 'error', 'error': {'code': 'TIMEOUT'}} if code == 'native_timeout' else
              {'kind': 'aborted', 'reason': {'kind': 'hook', 'reason': 'aiops:' + code}})
    try:
        publish(host, turn(reason))
        native = host.query('native-1')
        assert native['execution'] == 'failed' and native['stop_reason'] == code
    finally:
        host.close()
    fixture = scene(tmp_path / 'gateway', enabled=False)
    fixture.submit(start(fixture.state.target_id))
    native_id = next(iter(fixture.runtime.states))
    fixture.runtime.states[native_id].update(execution='failed', stop_reason=code)
    view = fixture.core.analysis(fixture.session, fixture.chat_id, request_id='budget')
    assert view['incomplete_reason'] == code and view['evidence_budget'] is None


def test_no_grant_real_bridge_step41_waits_for_parent_before_official_cancel(tmp_path):
    import subprocess
    from pathlib import Path
    from apps.aiops_dsh_runtime.tool_proxy import ToolProxy
    from apps.aiops_dsh_runtime.tool_gate import ToolCallGate
    from test_dsh_tool_proxy_lifecycle import Client, NODE
    from apps.aiops_dsh_runtime.model_transport import ModelTransport
    from test_dsh_model_transport import targets
    client, frames, errors, waits, timers = Client(), [], [], [], []
    operations, clock = LifecycleOperations(), Clock()
    model = revision(1)
    ident = {**identity(), 'model_revision': model.revision}
    bound = threading.Event()
    class BindingProxy(ToolProxy):
        def bind(self, *args, **kwargs):
            generation = super().bind(*args, **kwargs)
            bound.set()
            return generation
    proxy = BindingProxy(ToolCallGate(request_id_factory=lambda: '0' * 32), None,
        response_dir=tmp_path/'responses', runtime_epoch=lambda: 'epoch', operations=operations)
    class Sdk:
        alive, quiesced = True, False
        def __init__(self): self.client = client
        def start(self): pass
        def dispatch(self, *args, **kwargs):
            binding = json.loads((tmp_path/'tool-binding.json').read_text())
            stale = {'generation': binding['generation'], 'native_id': ident['native_id'],
                'input_operation_id': ident['operation_id'], 'child_generation': ident['child_generation'],
                'reason': 'step_budget_exhausted'}
            client.subscription.drained.clear()
            for changes in ({'generation': binding['generation'] - 1},
                            {'input_operation_id': 'other-input'}, {'child_generation': 'other-child'}):
                client.send({**stale, **changes}, 'aiops.dsh.tool-proxy.stop')
            assert client.subscription.drained.wait(1)
            assert 'stop_reason' not in json.loads((tmp_path/'tool-binding.json').read_text())
            process.stdin.write('x'); process.stdin.flush()
        def wait(self, native_id, *, timeout_seconds): waits.append(timeout_seconds)
        def close(self): self.quiesced = True
    def timer(interval, callback):
        value = Timer(clock, interval, callback); timers.append(value); return value
    def factory(*args, **kwargs):
        nonlocal transport
        transport = ModelTransport(*args, **kwargs, operations=operations)
        return transport
    transport = None
    execution = NativeExecution(operations=operations, sdk_factory=lambda _: Sdk(),
        transport_factory=factory, tool_proxy=lambda _: proxy, timer_factory=timer,
        check_open=lambda: None, check_available=lambda: None)
    root = Deadline.after(920, reserve=20)
    script = r'''
import {readFileSync,readSync} from 'node:fs'; import {pathToFileURL} from 'node:url';
const {context}=await import(pathToFileURL(process.argv[2])), host=context('native');
const {apply}=await import(pathToFileURL(process.argv[1])); const cancels=[];
host.agent.cancel=cause=>cancels.push(cause);
apply(host.ctx,{responseDir:process.argv[3]+'/responses',bindingPath:process.argv[3]+'/tool-binding.json'});
await host.emit('agent/created',{agent:host.agent});
const registered=JSON.parse(readFileSync(process.argv[3]+'/tool-binding.json'));
// Hold this same microtask until Python has configured and dispatched. No poll
// can refresh the Agent's registered identity before its immediate step41.
readSync(0,Buffer.alloc(1),0,1,null);
async function step(n) {let next=async()=>({kind:'enter'});
 for(const cb of [...host.listeners.get('agent/pre-step')].reverse()) {
 const tail=next;next=()=>cb({agent:host.agent,step:n},tail)}return next()}
const decisions=[await step(40),await step(41)];host.dispose();
process.stdout.write(JSON.stringify({jsonrpc:'2.0',method:'test.done',params:{decisions,cancels,registered}})+'\n');
'''
    process = reader = None
    def bind():
        try:
            with operations.scope(root): execution.bind_input(ident, None)
        except Exception as error: errors.append(error)
    def receive():
        try:
            for line in process.stdout:
                value = json.loads(line); frames.append(value)
                if value['method'] != 'test.done': client.send(value['params'], value['method'])
        except Exception as error: errors.append(error)
    try:
        with operations.scope(root):
            execution.activate(model, targets(model), lambda *a: None, lambda: None)
            execution.prepare_input(ident)
            # Bind writes the file before waiting for the real plugin's ack.
            binder = threading.Thread(target=bind)
            binder.start()
            assert bound.wait(1)
            process = subprocess.Popen([NODE, '--input-type=module', '-e', script,
                str(Path('apps/aiops_dsh_runtime/tool_proxy.js').resolve()),
                str(Path('tests/fixtures/dsh_tool_context.mjs').resolve()), str(tmp_path)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            reader = threading.Thread(target=receive); reader.start()
            binder.join(3); assert not binder.is_alive() and not errors
            execution.dispatch('native', 'input', action='start', execution_deadline=root)
            assert process.wait(5) == 0
            reader.join(1)
            assert not errors and not reader.is_alive() and process.stderr.read() == ''
            stop = next(frame['params'] for frame in frames if frame['method'] == 'aiops.dsh.tool-proxy.stop')
            registered = frames[-1]['params']['registered']
            assert stop == {'generation': registered['generation'], 'native_id': 'native',
                'input_operation_id': ident['operation_id'], 'child_generation': ident['child_generation'],
                'reason': 'step_budget_exhausted'}
            assert registered['input_operation_id'] == ident['operation_id']
            assert registered['child_generation'] == ident['child_generation']
            assert frames[-1]['params']['decisions'] == [{'kind':'enter'}, {'kind':'reject'}]
            assert frames[-1]['params']['cancels'] == [{'kind':'hook','reason':'aiops:step_budget_exhausted'}]
            assert execution.wait('native') == 'provider_unavailable' and waits == [900]
            assert transport.sealed_results() == {'admission_closed': True, 'admitted': 0, 'pending': 0}
            assert execution.parent_result(ident)['identity'] == ident
            assert execution.retire_input(ident)
    finally:
        if process is not None:
            if process.poll() is None:
                with suppress(BrokenPipeError): process.stdin.write('x'); process.stdin.flush()
            process.wait(5)
            if reader is not None: reader.join(1)
            process.stdin.close(); process.stdout.close(); process.stderr.close()
        with operations.scope(Deadline.after(3), cleanup=True): execution.cleanup()
        assert all(not value.is_alive() for value in timers)


def test_business_without_callback_configuration_still_installs_control_hook(tmp_path):
    import yaml
    from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
    from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig
    from test_dsh_tool_proxy_lifecycle import Client
    from test_dsh_model_transport import targets
    configs = []
    class Sdk:
        alive, quiesced = True, False
        def __init__(self, config): self.client = Client(); configs.append(config)
        def start(self): pass
        def close(self): self.quiesced = True
    class Transport:
        base_url, marker = 'http://127.0.0.1:1/v1', 'synthetic'
        def start(self): pass
        def close(self): pass
    model = revision(1)
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=tmp_path/'home', workspace=tmp_path),
        targets(model), sdk_factory=Sdk, transport_factory=lambda *a, **kw: Transport())
    ident = {**identity(), 'model_revision': model.revision}
    try:
        runtime.start(); runtime.activate(model); runtime.prepare_input(ident)
        assert all(not config.initialize_model for config in configs[:-1])
        assert configs[-1].initialize_model
        patch = yaml.safe_load(configs[-1].extra_patches[-1].read_text())
        plugin = next(block for block in patch if 'insert' in block)['insert'][0]
        assert plugin['id'] == 'aiops-tool-proxy'
        binding = plugin['config']['bindingPath']
        assert ident['child_generation'] in binding
        assert runtime.retire_input(ident)
    finally:
        runtime.close()


def test_trusted_timeout_is_never_reclassified_by_later_budget_cancel():
    results = []
    with upstream(status=408) as (port, _):
        with relay(revision(port), on_result=results.append) as transport:
            assert request(transport)[0] == 504
            assert transport.wait_for_results(1)
            transport.stop_turn()
            assert results == ['timeout']


def test_blocked_observer_retains_pending_instead_of_certifying_cancel_cleanup(tmp_path):
    import traceback
    record = {}
    receipt = tmp_path/'blocked-observer.json'
    entered, upstream_release, observer_release = threading.Event(), threading.Event(), threading.Event()
    observed, cancelled, sdk_release = threading.Event(), threading.Event(), threading.Event()
    results, controls, waits, timers, wait_errors = [], [], [], [], []
    clock, operations = Clock(), LifecycleOperations()
    ident = identity()
    def stream(writer):
        entered.set(); upstream_release.wait(8); writer.write(b'data: [DONE]\n\n')
    class Sdk:
        alive, quiesced, client = True, False, object()
        def start(self): pass
        def dispatch(self, *args, **kwargs): return 'ack'
        def wait(self, native_id, *, timeout_seconds):
            waits.append(timeout_seconds); assert sdk_release.wait(8)
        def close(self): self.quiesced = True
    class Proxy:
        def attach(self, client): pass
        def configure_turn(self, deadline, stop, identity): self.identity = identity
        def close_admission(self): self.closed = True
        def request_stop(self, reason):
            assert self.closed and transport.sealed_results()['admission_closed']
            controls.append((self.identity, reason, operations.current_deadline()))
            cancelled.set()
        def detach(self): pass
    def timer(interval, callback):
        value = Timer(clock, interval, callback); timers.append(value); return value
    with upstream(stream=stream) as (port, _):
        from apps.aiops_dsh_runtime.model_transport import ModelTransport
        from test_dsh_model_transport import targets
        model = revision(port, timeout=10)
        ident['model_revision'] = model.revision
        def factory(value, policy, *, on_result):
            def observe(reason):
                observed.set(); assert observer_release.wait(8)
                results.append(reason); on_result(reason)
            return ModelTransport(value, policy, on_result=observe, operations=operations,
                resolver=lambda *args: ['127.0.0.1'])
        execution = NativeExecution(operations=operations, sdk_factory=lambda _: Sdk(),
            transport_factory=factory, tool_proxy=lambda _: Proxy(), timer_factory=timer,
            check_open=lambda: None, check_available=lambda: None)
        root = Deadline.after(920, reserve=20)
        def config(value, *args):
            nonlocal transport
            transport = value
        transport = None
        def wait():
            try:
                with operations.scope(Deadline.after(.03)):
                    execution.wait(ident['native_id'])
            except Exception as error: wait_errors.append(error)
        waiter = threading.Thread(target=wait)
        with ThreadPoolExecutor(max_workers=1) as workers:
            try:
                with operations.scope(root):
                    execution.activate(model, targets(model), config, lambda: None)
                    execution.prepare_input(ident)
                    execution.dispatch(ident['native_id'], 'input', action='start', execution_deadline=root)
                future = workers.submit(request, transport)
                assert entered.wait(1)
                clock.advance(600)
                assert observed.wait(1)
                assert cancelled.wait(.5), 'Cancel must start while the parent observer is blocked'
                assert controls[0][:2] == (ident, BUDGET) and len(controls) == 1
                assert controls[0][2].expires_at <= root.expires_at
                assert not observer_release.is_set() and results == []
                waiter.start(); waiter.join(1)
                assert not waiter.is_alive() and isinstance(wait_errors[0], DeadlineExpired)
                timers[0].join(3)
                assert not timers[0].is_alive()
                assert not transport.wait_for_results(0)
                assert transport.sealed_results() == {'admission_closed': True, 'admitted': 1, 'pending': 1}
                assert execution.parent_result(ident) is None and execution.has_inputs
                with operations.scope(Deadline.after(.03), cleanup=True), pytest.raises(BaseExceptionGroup) as caught:
                    execution.retire_input(ident)
                assert caught.value.subgroup(lambda error: isinstance(error, DeadlineExpired)) is not None
                assert operations.snapshot()['running'] >= 1 and operations.snapshot()['expired'] >= 1
                assert execution.has_inputs and waits == [900]
            except BaseException:
                record['primary'] = traceback.format_exc()
                record['sealed_before_cleanup'] = transport.sealed_results() if transport else None
                receipt.write_text(json.dumps(record, indent=2))
                raise
            finally:
                observer_release.set(); upstream_release.set(); sdk_release.set()
                if waiter.ident is not None: waiter.join(1)
                for value in timers: value.cancel(); value.join(3)
                if 'future' in locals():
                    with suppress(http.client.HTTPException, OSError): future.result(timeout=2)
                try:
                    with operations.scope(Deadline.after(3), cleanup=True):
                        operations.collect(); cleanup_errors = execution.cleanup()
                    record['cleanup_errors'] = [repr(error) for error in cleanup_errors]
                except BaseException:
                    record['cleanup_exception'] = traceback.format_exc()
                    if 'primary' not in record: raise
                finally:
                    receipt.write_text(json.dumps(record, indent=2))
            assert transport.wait_for_results(1) and results == ['local_cancelled']
            assert len(controls) == 1 and waits == [900]


def _result_delivery_trial(tmp_path, mode):
    import traceback
    from urllib.parse import urlsplit
    from apps.aiops_dsh_runtime.model_transport import ModelTransport
    from apps.aiops_dsh_runtime.native_execution import ParentOutcomes
    from aiops.contracts.dsh_model_provider import VerificationResult
    from tests.model_provider_support import build_test_model_provider
    from test_dsh_model_transport import targets, HOST, BODY
    release, entered, timer_ready, cancel_entered = (threading.Event() for _ in range(4))
    callbacks, timers, launches, errors, clients = [], [], [], [], []
    receipt, record = tmp_path/'trial.json', {'mode': mode}
    wall = Deadline.after(12)
    refused = OSError('fixture observer launch refused')
    outcomes = ParentOutcomes()
    logical = [time.monotonic()]
    root = Deadline.after(920, reserve=20, clock=lambda: logical[0])
    def launch(worker):
        if worker.name == 'dsh-owned-result-observer':
            launches.append(time.monotonic())
            if mode == 'launch_rejected': raise refused
        before = time.monotonic(); worker.start()
        if isinstance(worker, threading.Timer):
            timers.append(worker); record['T_upper'] = before + worker.interval
            timer_ready.set()
    def observe(reason):
        if mode == 'near_t': assert cancel_entered.wait(wall.remaining())
        callbacks.append(reason); outcomes.record(reason)
    operations = LifecycleOperations(start_thread=launch)
    def stream(writer):
        entered.set(); assert release.wait(wall.remaining())
        writer.write(b'data: [DONE]\n\n')
    def state():
        with sqlite3.connect(owner.db_path) as conn:
            return {name: conn.execute('SELECT * FROM '+name).fetchall() for name in
                ('model_provider_availability', 'model_provider_verifications', 'model_provider_failure_cutoffs')}
    def client():
        url = urlsplit(transport.base_url)
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=8)
        try:
            conn.request('POST', '/v1/chat/completions', BODY,
                {'Content-Type':'application/json', 'Authorization':'Bearer '+transport.marker})
            response = conn.getresponse(); clients.append(response.read())
        except (OSError, http.client.HTTPException) as error: clients.append(type(error).__name__)
        finally: conn.close()
    def cancel():
        try:
            if mode == 'near_t':
                assert timer_ready.wait(1)
                threading.Event().wait(max(0, record['T_upper'] + .005 - time.monotonic()))
            elif mode == 'root_expired': logical[0] = root.expires_at
            record.update(cancel_at=time.monotonic(), callbacks_before_cancel=list(callbacks),
                          parent_before_cancel=transport.sealed_results())
            cancel_entered.set()
            with operations.scope(Deadline.after(0 if mode == 'scope_expired' else 1), cleanup=True):
                transport.stop_turn()
        except BaseException as error: errors.append(error)
    client_thread = cancel_thread = transport = None
    primary = None
    with upstream(stream=stream) as (port, calls):
        key = tmp_path/'key'; key.write_bytes(b'k'*32)
        owner = build_test_model_provider(tmp_path/'provider.db', key, clock=lambda: 100.0)
        revision_id = owner.save({'endpoint':f'http://{HOST}:{port}/v1', 'endpoint_scope':'cluster_internal',
            'model':'approved-model', 'timeout_seconds':5, 'api_key':'synthetic-only'}, actor_id='fixture')['configuration_revision']
        owner.start_verification(expected_revision=revision_id, actor_id='fixture', operation_id='verify')
        assert owner.run_verification_once(lambda *_: VerificationResult.succeeded(latency_ms=1, provider_summary='fixture'))
        model = owner.provider_for_new_job(); assert model.timeout_seconds == 5
        deliveries = ImageDeliveryReceipts(owner.db_path)
        ident = {**identity(), 'model_revision':revision_id}
        owner.reserve_input(deliveries, ident, -1, 0)
        deliveries.mark_attempting(ident); deliveries.mark_accepted(ident)
        before = state()
        transport = ModelTransport(model, targets(model), resolver=lambda *_:['127.0.0.1'],
            operations=operations, on_result=observe, start_thread=launch)
        transport.begin_turn(0, execution_deadline=root)
        try:
            transport.start()
            client_thread = threading.Thread(target=client, name='b03-client'); client_thread.start()
            assert entered.wait(1) and timer_ready.wait(1)
            cancel_thread = threading.Thread(target=cancel, name='b03-cancel'); cancel_thread.start()
            cancel_thread.join(min(7, wall.remaining())); assert not cancel_thread.is_alive()
            if mode == 'near_t':
                assert not errors, errors
                assert record['cancel_at'] >= record['T_upper']
                assert record['callbacks_before_cancel'] == []
                assert record['parent_before_cancel']['pending'] == 1
                assert transport.wait_for_results(1) and callbacks == ['timeout'] and len(launches) == 1
                parent = {'identity':ident, **outcomes.aggregate(), **transport.sealed_results()}
                assert parent['admitted'] == parent['settled'] == parent['failed'] == 1 and parent['pending'] == 0
                assert parent['local_cancelled'] == 0 and parent['reason_code'] == 'timeout'
                native = {'native_id':ident['native_id'], 'input_operation_id':ident['operation_id'],
                    'model_revision':revision_id, 'input_profile_digest':ident['profile_digest'],
                    'input_runtime_epoch':'epoch', 'image_count':0, 'input_seq':0, 'turn_start_seq':1,
                    'turn_end_seq':2, 'execution':'failed', 'stop_reason':BUDGET}  # Declared native fixture, no native fence.
                deliveries.freeze(ident['native_id'], ident['operation_id'], native,
                    {'state':'failed', 'error_code':BUDGET}, identity=ident, parent=parent)
                assert owner.record_input_result(deliveries, ident)
                applied = state(); assert owner.record_input_result(deliveries, ident) and state() == applied
                assert owner.detail()['availability']['reason_code'] == 'timeout'
                assert owner.detail()['availability']['state'] == 'degraded'
                assert applied['model_provider_verifications'] == before['model_provider_verifications']
                assert len(applied['model_provider_failure_cutoffs']) == 1
                assert deliveries.get(ident)['provider_applied'] == 1 and deliveries.get(ident)['quiesced'] == 0
                assert deliveries.project(ident['native_id'], native)['state'] == 'unknown'
                record['parent'] = parent
            else:
                assert len(errors) == 1 and isinstance(errors[0], BaseExceptionGroup)
                if mode == 'launch_rejected': assert errors[0].exceptions[0].__cause__ is refused
                started = time.monotonic()
                with operations.scope(Deadline.after(3), cleanup=True), pytest.raises(BaseExceptionGroup): transport.stop_turn()
                assert time.monotonic() - started < 1.2
                assert time.monotonic() < record['cancel_at'] + 1.3, 'No fresh observer window on reentry'
                assert len(launches) == int(mode == 'launch_rejected') and callbacks == []
                assert not transport.wait_for_results(0)
                assert transport.sealed_results() == {'admission_closed':True, 'admitted':1, 'pending':1}
                assert deliveries.get(ident)['provider_applied'] == 0 and deliveries.get(ident)['quiesced'] == 0
                assert state() == before
            assert len(calls) == 1
            record.update(status='passed', callbacks=list(callbacks), observer_launches=len(launches),
                          sealed=transport.sealed_results())
        except BaseException:
            primary = traceback.format_exc(); record.update(status='failed', primary=primary)
            receipt.write_text(json.dumps(record, indent=2))  # Durable before any cleanup attempt.
            raise
        finally:
            release.set()
            cleanup_errors = []
            try:
                with operations.scope(Deadline.after(min(1, wall.remaining())), cleanup=True): transport.close(timeout_seconds=1)
            except BaseException:
                cleanup_errors.append(traceback.format_exc())
            for thread in (cancel_thread, client_thread, *timers):
                if thread is not None: thread.join(wall.remaining())
            record.update(cleanup_errors=cleanup_errors, threads_alive=[thread.name for thread in
                (cancel_thread, client_thread, *timers) if thread is not None and thread.is_alive()],
                operations_settled=operations.settle(Deadline.after(min(1, wall.remaining()))))
            receipt.write_text(json.dumps(record, indent=2))
            if primary is None:
                assert not record['threads_alive'] and record['operations_settled']
                if mode == 'near_t': assert not cleanup_errors, cleanup_errors
                else: assert cleanup_errors and transport.sealed_results()['pending'] == 1


def test_t5_timeout_cancel_delivers_one_parent_result_and_one_provider_application(tmp_path):
    _result_delivery_trial(tmp_path, 'near_t')


@pytest.mark.parametrize('mode', ['launch_rejected', 'scope_expired', 'root_expired'])
def test_unstarted_result_observer_retains_pending_and_later_stop_is_bounded(tmp_path, mode):
    _result_delivery_trial(tmp_path, mode)
