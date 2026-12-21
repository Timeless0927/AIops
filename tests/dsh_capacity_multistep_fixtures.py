"""N1 scripts over the existing real SDK / signed Gateway native fixture."""
import json
import threading
import time
from contextlib import contextmanager

from dsh_tool_native_fixtures import LoopbackModel
from test_dsh_native_lifetime_integration import until
from test_dsh_runtime_compaction_native import wire
from test_dsh_runtime_service import input_for
from tool_access_fixtures import issuing_input

from apps.aiops_dsh_runtime.gateway_tool_callback import GatewayToolCallback
from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryReceipts


class NativeCapacitySteps:
    """Two real HTTP gates, input producer and public durable proof reader."""

    def __init__(self, fixture, monkeypatch, *, scenario):
        self.f = fixture
        self.scenario = scenario
        self.kinds = ('interactive', 'alert')
        self.arrived = {kind: threading.Event() for kind in self.kinds}
        self.release = {kind: threading.Event() for kind in self.kinds}
        self.blocked, self.events, self.requests, self.callbacks = set(), [], [], []
        self.lock = threading.Lock()
        self.phase = 'seed' if scenario == 'compaction' else 'pair'
        self.counts = {kind: 0 for kind in self.kinds}
        self.deliveries = ImageDeliveryReceipts(fixture.root / 'admission.db')
        self.operations = {}
        original = GatewayToolCallback.call

        def callback(owner, admission, *, runtime_epoch):
            call = admission.call
            value = {key: call[key] for key in ('native_id', 'input_operation_id', 'request_id', 'tool_call_id')}
            value['runtime_epoch'] = runtime_epoch
            result = original(owner, admission, runtime_epoch=runtime_epoch)
            value['status'] = result['status']
            with self.lock:
                self.callbacks.append(value)
            return result

        monkeypatch.setattr(GatewayToolCallback, 'call', callback)
        fixture.model.respond = self.respond

    def respond(self, body):
        raw = json.dumps(body['messages'])
        kind = next(kind for kind in self.kinds if 'N1_' + kind in raw)
        summary = 'acting as a compaction engine' in json.dumps(body['messages'][-1])
        with self.lock:
            index = self.counts[kind]
            self.counts[kind] += 1
            entry = {'kind': kind, 'phase': self.phase, 'index': index,
                     'summary': summary, 'last_role': body['messages'][-1]['role']}
            self.requests.append(entry)
            assert len(self.requests) <= 10, 'bounded N1 scenario exceeded request script'
            gate = self.phase == 'pair' and index == 0
            if gate:
                self.blocked.add(kind)
                self.events.append({'arrived': kind, 'blocked': sorted(self.blocked), 'at': time.monotonic()})
        if gate:
            self.arrived[kind].set()
            assert self.release[kind].wait(20), 'N1 HTTP gate not released'
            with self.lock:
                self.blocked.remove(kind)
        if self.phase == 'seed':
            return wire('N1_SEED_' + kind)
        if summary:
            return wire('## Critical Context\n- N1_' + kind + ' retained independently.')
        if self.scenario == 'compaction':
            if kind == 'interactive' and index == 0:
                return wire('', 'length', 65536)
            return wire('N1_RECOVERED_' + kind)
        if body['messages'][-1]['role'] == 'tool':
            return wire('N1_TOOL_OK_' + kind)
        return LoopbackModel.tool('k8s_deployment_status', '{}'), 'tool_calls'

    def submit(self, kind, *, action='start', grant=None, operation=None):
        native = 'N1-' + kind
        operation = operation or (issuing_input(self.f.gateway, grant) if grant else 'n1-' + self.phase + '-' + kind)
        assert operation is not None
        value = {**input_for(self.f.service, action=action, operation_id=operation),
                 'purpose': 'investigation', 'capacity_class': kind, 'content': 'N1_' + kind,
                 'model_revision': self.f.revision.revision}
        if action != 'start':
            value['expected_cursor'] = self.f.service.view(native)['cursor']
        result = self.f.service.submit(native, value, tool_grant=grant)
        assert result[0] == 202
        self.operations[kind] = operation
        return result

    def row(self, kind):
        return self.deliveries.lookup_operation(self.operations[kind])

    def quiesce(self, kind):
        until(lambda: self.row(kind)['quiesced'] == 1, seconds=10)
        row = self.row(kind)
        assert row['native_id'] == 'N1-' + kind and row['capacity_class'] == kind
        assert row['outcome'] == 'complete' and row['provider_applied'] == 1
        assert row['parent_admitted'] == row['parent_settled'] >= 1 and row['parent_failed'] == 0
        return row

    def start_pair(self, *, grants=None, continue_interactive=False):
        self.phase = 'pair'
        self.counts = {kind: 0 for kind in self.kinds}
        for kind in self.kinds:
            self.submit(kind, action='continue' if continue_interactive and kind == 'interactive' else 'start',
                        grant=(grants or {}).get(kind))
            assert self.arrived[kind].wait(6), kind
        assert self.events[-1]['blocked'] == ['alert', 'interactive']

    def history(self, kind):
        return self.f.service.history('N1-' + kind)['events']

    def save(self, name, **extra):
        value = {'requests': self.requests, 'overlap': self.events, 'callbacks': self.callbacks,
                 'proofs': {kind: self.row(kind) for kind in self.operations},
                 'snapshot': self.f.service.snapshot(), **extra}
        (self.f.root / (name + '.json')).write_text(json.dumps(value, indent=2))


@contextmanager
def capacity_steps(fixture, monkeypatch, *, scenario):
    """Old fixture owns sockets/Popen from creation; release gates even on failure."""
    case = NativeCapacitySteps(fixture, monkeypatch, scenario=scenario)
    try:
        yield case
    finally:
        for event in case.release.values():
            event.set()
        try:
            closed = fixture.service.close()
            cleanup = {'service_close': closed}
        except BaseException as error:  # Preserve failed close separately.
            cleanup = {'close_error': type(error).__name__}
            raise
        finally:
            root = fixture.runtime.native_root
            cleanup.update(leases=[p.name for p in root.directory.glob('lease-*.lock')],
                           root_closed=root.close(), flush='unknown', descendant_wait='unknown')
            (fixture.root / 'n1-close.json').write_text(json.dumps(cleanup, indent=2))
