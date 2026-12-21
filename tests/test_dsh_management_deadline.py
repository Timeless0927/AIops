"""Closed-state management budgets over real owners and owned SQLite."""
import itertools
import sqlite3
import threading
import time
from contextlib import suppress

import pytest

from apps.aiops_dsh_runtime.lifecycle_budget import Deadline, LifecyclePolicy
from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations
from apps.aiops_dsh_runtime.model_provider import ModelProviderConfiguration
from apps.aiops_dsh_runtime.model_provider_crypto import CredentialCipher
from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository
from apps.aiops_dsh_runtime.model_provider_http import ModelProviderHTTPAdapter
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_transport import ModelTransport
from dsh_transport_io import OwnedTransportIO
from apps.aiops_dsh_runtime.sdk_adapter import DshSdkAdapter, DshRuntimeConfig
from apps.aiops_dsh_runtime.service import RuntimeService
from test_dsh_model_configuration_write_barrier import Harness, FIELDS, TARGET, ROOT


class ManagementRig:
    def __init__(self, root, *, autostart=True, start_hook=None):
        root.mkdir(parents=True, exist_ok=True)
        self.operations = LifecycleOperations()
        self.policy = LifecyclePolicy(configuration_seconds=.18, verification_seconds=.28,
                                      cleanup_seconds=.08, direct_close_seconds=.12)
        self.sdks, self.harnesses, self.transports, self.workers = [], [], [], []
        self.io = OwnedTransportIO()
        self.resolving, self.release = threading.Event(), threading.Event()
        self.cleanup_hook = self.cleanup_error = None
        self.start_hook = start_hook
        self.factory_hook = None
        self.runs, self.block_dns = 0, False
        self.ids = itertools.count()
        self.owner = ModelProviderConfiguration(ModelProviderRepository(root/'provider.db', operations=self.operations),
            CredentialCipher(b'k'*32, nonce_source=lambda n: next(self.ids).to_bytes(n, 'big')),
            clock=lambda: 1700000000., revision_id=lambda: 'revision-'+str(next(self.ids)),
            verification_nonce=lambda: 'owned-nonce', operations=self.operations)
        self.revision = self.owner.save(FIELDS, actor_id='operator', operation_id='seed')['configuration_revision']
        binary = root/'never-run'
        binary.write_text('never execute')
        config = DshRuntimeConfig(dsh_home=root/'home', workspace=root/'work', runtime_dir=root/'runtime', dsh_bin=binary)
        def sdk(config):
            def harness(**kwargs):
                if self.factory_hook:
                    self.factory_hook()
                value = Harness(self, config)
                self.harnesses.append(value)
                return value
            value = DshSdkAdapter(config, harness_factory=harness, version_provider=lambda _: '0.2.1rc2',
                                  operations=self.operations)
            self.sdks.append(value)
            return value
        self.targets = ApprovedModelTargets([TARGET])
        def transport(revision, targets, **kwargs):
            def resolver(host, port):
                self.resolving.set()
                self.release.wait()
                return ['127.0.0.1']
            def start(thread):
                self.workers.append(thread)
                thread.start()
            value = ModelTransport(revision, targets, socket_io=self.io, resolver=resolver,
                                   start_thread=start, operations=self.operations, **kwargs)
            self.transports.append(value)
            return value
        self.native = NativeModelRuntime(config, self.targets, sdk_factory=sdk, transport_factory=transport,
                                         operations=self.operations)
        self.service = RuntimeService(self.native, verify_profile=lambda: 'a'*64, model_provider=self.owner,
                                      operations=self.operations, policy=self.policy)
        self.http = ModelProviderHTTPAdapter(self.owner, management_guard=self.service.management_guard,
            start_management_task=self.service.start_management_task, probe=self.native.probe,
            activate=self.service.activate, deactivate=self.service.deactivate,
            runtime_state=self.service.runtime_state, approved_targets=self.targets,
            operations=self.operations, policy=self.policy)
        if autostart:
            self.service.start()

    def request(self, method='PUT', operation='change'):
        value = dict(actor_id='operator', operation_id=operation, expected_revision=self.revision)
        if method == 'PUT':
            value.update(FIELDS, model='changed')
        return self.http.dispatch(method, ROOT, value, role='gateway')

    def snapshot(self):
        with sqlite3.connect(self.owner.db_path) as db:
            tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {name: list(db.execute('SELECT * FROM "'+name+'" ORDER BY rowid')) for name in tables}

    def close(self):
        self.cleanup_hook = self.start_hook = self.cleanup_error = None
        self.release.set()
        complete = False
        for _ in range(5):
            try:
                with self.operations.scope(Deadline.after(2), cleanup=True):
                    complete = self.service.close() is not False
            except BaseException:
                complete = False
            if self.operations.settle(Deadline.after(1)) and complete:
                self.operations.collect()
                break
        assert complete and not self.operations.snapshot()['running']
        for worker in set(self.workers) | self.io.threads:
            if worker is threading.current_thread():
                continue
            worker.join(1)
            assert not worker.is_alive()
        self.io.close()


@pytest.fixture
def rig(tmp_path):
    value = ManagementRig(tmp_path)
    try:
        yield value
    finally:
        value.close()


@pytest.mark.parametrize('method', ['PUT', 'DELETE'])
def test_expired_prepare_never_enters_configuration_transaction(rig, method):
    before = rig.snapshot()
    entered, release = threading.Event(), threading.Event()
    def cleanup():
        entered.set()
        release.wait()
    rig.cleanup_hook = cleanup
    started = time.monotonic()
    try:
        status, _ = rig.request(method)
        assert status == 503 and entered.is_set()
        assert time.monotonic() - started < 1
        assert rig.snapshot() == before, 'PUBLIC_EXPIRED_PREPARATION_COMMITTED'
        assert rig.operations.snapshot()['running'] > 0
        counts = len(rig.sdks), len(rig.harnesses)
        assert rig.request(method, 'later')[0] >= 400
        assert (len(rig.sdks), len(rig.harnesses)) == counts
    finally:
        release.set()
        rig.close()


def test_configuration_only_commit_and_replay_do_not_start_model(rig):
    status, value = rig.request()
    assert status == 200, value
    assert value['model_provider']['readiness'] == 'not_ready'
    counts = len(rig.harnesses), rig.runs
    assert rig.request()[0] == 200
    assert (len(rig.harnesses), rig.runs) == counts
    assert rig.runs == 0


def test_final_cas_conflict_has_no_request_mutation(rig):
    with sqlite3.connect(rig.owner.db_path) as db:
        db.execute("CREATE TRIGGER reject_configuration BEFORE INSERT ON model_provider_revisions BEGIN SELECT RAISE(ABORT, 'owned'); END")
    before = rig.snapshot()
    assert rig.request()[0] >= 400
    assert rig.snapshot() == before


def test_stop_gate_does_not_wait_for_db_or_binding_file_io(rig):
    rig.service.begin_shutdown()
    assert rig.request()[0] >= 400
    assert rig.runs == 0


def test_expired_probe_keeps_debt_after_worker_and_token_finish(rig):
    rig.block_dns = True
    payload = dict(actor_id='operator', operation_id='probe-budget', expected_revision=rig.revision)
    status, _ = rig.http.dispatch('POST', ROOT+'/test', payload, role='gateway')
    assert status == 202
    assert rig.resolving.wait(1)
    # Waiting for the management body is distinct from the retained DNS/transport debt.
    rig.service.drain(.4)
    counts = len(rig.sdks), len(rig.transports), rig.runs
    assert rig.request('DELETE')[0] >= 400
    for _ in range(2):
        with suppress(BaseException):
            rig.service.close()
        assert any(worker.is_alive() for worker in rig.workers)
        assert (len(rig.sdks), len(rig.transports), rig.runs) == counts
    rig.release.set()
    rig.close()
    assert not any(worker.is_alive() for worker in rig.workers)


def test_commit_permission_and_timeout_do_not_invent_rollback(rig, monkeypatch):
    original = sqlite3.connect
    entered, release = threading.Event(), threading.Event()
    once = threading.Event()
    def connect(*args, **kwargs):
        connection = original(*args, **kwargs)
        def trace(sql):
            if sql == 'COMMIT' and not once.is_set():
                once.set()
                entered.set()
                release.wait()
        connection.set_trace_callback(trace)
        return connection
    monkeypatch.setattr(sqlite3, 'connect', connect)
    before = rig.snapshot()
    try:
        status, _ = rig.request()
        assert entered.is_set() and status == 503
        assert rig.operations.snapshot()['running'] > 0
        assert rig.snapshot() == before
        counts = len(rig.sdks), rig.runs
        assert rig.request(operation='another')[0] >= 400
        assert (len(rig.sdks), rig.runs) == counts
    finally:
        release.set()
        rig.close()
    # The original permitted commit may have finished. No compensation/restoration is allowed.
    assert rig.snapshot() != before


def test_late_harness_is_closed_by_original_production_owner(tmp_path):
    rig = ManagementRig(tmp_path, autostart=False)
    entered, release = threading.Event(), threading.Event()
    def factory():
        entered.set()
        release.wait()
    rig.factory_hook = factory
    try:
        with rig.operations.scope(Deadline.after(.03)):
            with pytest.raises(BaseException):
                rig.service.start()
        assert entered.is_set() and rig.harnesses == []
        for _ in range(2):
            with suppress(BaseException):
                rig.service.close()
        assert len(rig.sdks) == 1 and rig.harnesses == []
        assert rig.operations.snapshot()['running'] > 0
        release.set()
        rig.close()
        assert len(rig.harnesses) == 1 and rig.harnesses[0].closes > 0
        assert len(rig.sdks) == 1 and rig.runs == 0
    finally:
        release.set()
        rig.close()


def test_running_start_is_not_closed_concurrently_and_original_handle_is_retried(tmp_path):
    entered, release = threading.Event(), threading.Event()
    def start():
        entered.set()
        release.wait()
    rig = ManagementRig(tmp_path, autostart=False, start_hook=start)
    try:
        with rig.operations.scope(Deadline.after(.03)):
            with pytest.raises(BaseException):
                rig.service.start()
        assert entered.is_set() and len(rig.harnesses) == 1
        for _ in range(2):
            with suppress(BaseException):
                rig.service.close()
            assert rig.harnesses[0].closes == 0, 'PUBLIC_CLOSE_RACED_RUNNING_START'
        assert rig.operations.snapshot()['running'] > 0
        release.set()
        rig.close()
        assert len(rig.harnesses) == 1 and rig.harnesses[0].closes > 0
        assert rig.runs == 0
    finally:
        release.set()
        rig.close()


def _worker_deadlines(rig, now):
    observed = []
    finished = threading.Event()
    def observe():
        operations = rig.operations
        current = operations.current_deadline()
        cleanup = operations.cleanup_deadline(999)
        stage = operations.deadline(.05)
        with operations.scope(stage) as effective:
            same = operations.current_deadline() is effective
            stage_cleanup = operations.cleanup_deadline(999)
            now[0] += .01
            later = operations.current_deadline()
            later_cleanup = operations.cleanup_deadline(999)
        observed.append((current, cleanup, effective, stage_cleanup, later, later_cleanup, same))
        finished.set()
    rig.service.start_management_task(observe)
    assert finished.wait(1), 'PUBLIC_MANAGEMENT_WORKER_DID_NOT_EXECUTE'
    return observed[0]


def test_test_worker_keeps_original_test_root_and_cleanup_tail(rig):
    now = [100.0]
    clock = lambda: now[0]
    rig.operations.clock = clock
    root = rig.policy.management('test', clock)
    with rig.operations.scope(root):
        with rig.service.management_guard():
            current, cleanup, *_ = _worker_deadlines(rig, now)
    assert current.root is root.root and current.clock is clock
    assert (current.expires_at, current.work_until) == (root.expires_at, root.work_until)
    assert (cleanup.expires_at, cleanup.work_until) == (root.expires_at, root.expires_at)
    assert now[0] > 100 and rig.runs == 0


@pytest.mark.parametrize('cap,explicit_bounds', [(.24, None), (.12, None),
    (.24, (.40, .30)), (.24, (.22, .11))])
def test_management_worker_keeps_existing_nested_min(rig, cap, explicit_bounds):
    now = [100.0]
    original_clock = rig.operations.clock
    clock = lambda: now[0]
    rig.operations.clock = clock
    root = rig.policy.management('test', clock)
    parent = root.limited_by(cap)
    explicit = (Deadline(100+explicit_bounds[0], 100+explicit_bounds[1], clock)
                if explicit_bounds is not None else None)
    expected_e = min(parent.expires_at, explicit.expires_at) if explicit else parent.expires_at
    expected_w = min(parent.work_until, explicit.work_until) if explicit else parent.work_until
    with rig.operations.scope(parent) as ambient:
        assert rig.operations.current_deadline() is ambient
        with rig.service.management_guard(deadline=explicit):
            current, cleanup, stage, tail, later, later_tail, same = _worker_deadlines(rig, now)
    assert current.root is root.root and current.clock is clock
    assert (current.expires_at, current.work_until) == (expected_e, expected_w)
    assert (cleanup.expires_at, cleanup.work_until) == (expected_e, expected_e)
    assert same and stage.root is root.root and stage.clock is clock
    assert (stage.expires_at, stage.work_until) == (100.05, 100.05), 'PUBLIC_STAGE_MIN_IGNORED'
    assert (tail.expires_at, tail.work_until) == (100.05, 100.05)
    assert later is stage and (later_tail.expires_at, later_tail.work_until) == (100.05, 100.05)
    assert later.remaining() < stage.expires_at-100, 'PUBLIC_CLOCK_ADVANCE_REFUNDED_TIME'
    rig.operations.clock = original_clock
    assert rig.service.drain(1)
    rig.operations.clock = clock
    now[0] = parent.work_until + .01
    effects = []
    with rig.operations.scope(parent) as expired:
        assert rig.operations.current_deadline() is expired
        with pytest.raises(TimeoutError):
            with rig.service.management_guard():
                rig.service.start_management_task(lambda: effects.append('worker'))
    assert effects == [] and rig.runs == 0
    rig.operations.clock = original_clock


def test_unscoped_management_guard_keeps_configuration_default_and_reserve(rig):
    now = [100.0]
    clock = lambda: now[0]
    rig.operations.clock = clock
    assert rig.operations.current_deadline() is None
    with rig.service.management_guard():
        current, cleanup, *_ = _worker_deadlines(rig, now)
    assert current.clock is clock and cleanup.root is current.root
    assert current.expires_at == 100+rig.policy.configuration_seconds
    assert current.work_until == 100+rig.policy.configuration_seconds-rig.policy.cleanup_seconds
    assert cleanup.expires_at == cleanup.work_until == current.expires_at
    assert rig.operations.current_deadline() is None and rig.runs == 0
