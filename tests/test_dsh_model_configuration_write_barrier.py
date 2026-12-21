"""Configuration retirement and commit through real owners; external I/O only."""
from contextlib import suppress
import json
import os
import sqlite3
import threading
import time

import pytest

from dsh_transport_io import OwnedTransportIO
from apps.aiops_dsh_runtime.model_provider_http import ModelProviderHTTPAdapter
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_transport import ModelTransport
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshSdkAdapter
from apps.aiops_dsh_runtime.service import RuntimeService
from tests.model_provider_support import build_test_model_provider

ROOT = '/internal/v1/model-provider'
TARGET = dict(endpoint='http://write-owned.svc:49152/v1', endpoint_scope='cluster_internal',
              protocol='openai-completions')
FIELDS = dict(endpoint=TARGET['endpoint'], endpoint_scope=TARGET['endpoint_scope'],
              model='owned', timeout_seconds=10, api_key='synthetic-write-key')


def caught(call):
    try:
        return call()
    except BaseException as error:
        return error


def launch(call):
    results = []
    worker = threading.Thread(target=lambda: results.append(caught(call)))
    worker.start()
    return worker, results


def join(worker):
    worker.join(8)
    assert not worker.is_alive(), 'owned caller still alive'


class Harness:
    def __init__(self, rig, config):
        self.rig, self.config, self.client = rig, config, self
        self.closes = 0

    def start(self):
        if self.rig.start_hook:
            self.rig.start_hook()

    def close(self):
        self.closes += 1
        if self.rig.cleanup_hook:
            self.rig.cleanup_hook()
        if self.rig.cleanup_error:
            raise self.rig.cleanup_error

    def start_session(self, identifier):
        return self

    def run(self, content, **kwargs):
        rig = self.rig
        rig.runs += 1
        if rig.block_dns:
            transport = rig.transports[-1]
            body = b'{"model":"owned","messages":[]}'
            wire = (f'POST /v1/chat/completions HTTP/1.1\r\n'
                    f'Host: {transport.base_url.split("/")[2]}\r\nAuthorization: Bearer {transport.marker}\r\n'
                    f'Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n').encode() + body
            rig.io.enqueue(wire)
            assert rig.resolving.wait(4)
        raise ValueError('external failure only; no native/model success')


class Rig:
    def __init__(self, root):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.cleanup_error = self.cleanup_hook = self.start_hook = self.commit_hook = None
        self.sdks, self.harnesses, self.transports, self.workers = [], [], [], []
        self.runs, self.block_dns = 0, False
        self.resolving, self.release = threading.Event(), threading.Event()
        self.io = OwnedTransportIO()
        key = root/'key'
        key.write_bytes(b'k'*32)
        def clock():
            if self.commit_hook:
                self.commit_hook()
            return 1700000000.0
        self.owner = build_test_model_provider(root/'provider.db', key, clock=clock)
        self.revision = self.owner.save(FIELDS, actor_id='admin', operation_id='seed')['configuration_revision']
        binary = root/'never-execute'
        binary.write_text('owned text; never execute')
        self.targets = ApprovedModelTargets([TARGET])
        config = DshRuntimeConfig(dsh_home=root/'home', workspace=root/'work',
            runtime_dir=root/'runtime', dsh_bin=binary)
        self.native = NativeModelRuntime(config, self.targets, sdk_factory=self.sdk,
                                         transport_factory=self.transport)
        self.service = RuntimeService(self.native, verify_profile=lambda:'a'*64, model_provider=self.owner)
        self.http = ModelProviderHTTPAdapter(self.owner, management_guard=self.service.management_guard,
            start_management_task=self.service.start_management_task, probe=self.native.probe,
            activate=self.service.activate, deactivate=self.service.deactivate,
            runtime_state=self.service.runtime_state, approved_targets=self.targets)
        self.service.start()

    def sdk(self, config):
        def harness(**kwargs):
            result = Harness(self, config)
            self.harnesses.append(result)
            return result
        result = DshSdkAdapter(config, harness_factory=harness, version_provider=lambda _: '0.2.1rc2')
        self.sdks.append(result)
        return result

    def transport(self, revision, targets, **kwargs):
        def resolver(host, port):
            self.resolving.set()
            assert self.release.wait(12)
            return ['127.0.0.1']
        def start(worker):
            self.workers.append(worker)
            worker.start()
        result = ModelTransport(revision, targets, socket_io=self.io, resolver=resolver,
                                start_thread=start, **kwargs)
        self.transports.append(result)
        return result

    def request(self, method='PUT', operation='change', **changes):
        value = dict(actor_id='admin', operation_id=operation, expected_revision=self.revision)
        if method == 'PUT':
            value.update(FIELDS, model='changed')
        value.update(changes)
        return self.http.dispatch(method, ROOT, value, role='gateway')

    def snapshot(self):
        with sqlite3.connect(self.owner.db_path) as db:
            tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {table:list(db.execute('SELECT * FROM "'+table+'" ORDER BY rowid')) for table in tables}

    def counts(self):
        return len(self.sdks), len(self.transports), self.runs

    def capture(self, label):
        value = dict(label=label, counts=self.counts(), sdks=[id(x) for x in self.sdks],
            transports=[id(x) for x in self.transports], closes=[x.closes for x in self.harnesses],
            released=self.release.is_set(), workers=[dict(name=x.name, alive=x.is_alive()) for x in self.workers])
        (self.root/(label+'.json')).write_text(json.dumps(value, indent=2))

    def finish(self):
        self.cleanup_error = self.cleanup_hook = self.start_hook = self.commit_hook = None
        self.release.set()
        self.service.close()
        # External cleanup after public assertions also makes parent/mutant reds safe.
        for resource in [*self.sdks, *self.transports]:
            caught(resource.close)
        for worker in set(self.workers) | self.io.threads:
            if worker is threading.current_thread():
                continue
            join(worker)
        self.io.close()
        assert all(resource.released for resource in self.io.sockets)


@pytest.fixture
def rig(tmp_path):
    result = Rig(tmp_path/'execution')
    try:
        yield result
    finally:
        result.finish()


@pytest.mark.parametrize('method', ['PUT', 'DELETE'])
def test_put_delete_cleanup_failure_precedes_real_configuration_commit(rig, method):
    before = rig.snapshot()
    failure = OSError('external harness cleanup failure')
    rig.cleanup_error = failure
    status, body = rig.request(method)
    assert status == 503 and body['error']['code'] == 'owner_unavailable'
    assert rig.snapshot() == before, 'CONFIGURATION_COMMITTED_BEFORE_BARRIER'
    assert not rig.owner.mutation_exists('change')
    assert rig.owner.provider_for_revision(rig.revision).model == 'owned'
    original = rig.counts()
    for index in range(2):
        assert caught(rig.service.close) is failure
        rig.capture('same-resource-close-'+str(index))
    assert rig.counts() == original and rig.harnesses[0].closes >= 3
    rig.cleanup_error = None
    assert rig.service.close() is None
    assert rig.counts() == original
    assert getattr(caught(lambda: rig.native.probe(rig.owner.provider_for_revision(rig.revision),'no')),'code',None) == 'runtime_closed'


def test_finished_management_does_not_permit_writes_past_probe_debt(rig):
    rig.block_dns = True
    request = dict(actor_id='admin', operation_id='failed-probe', expected_revision=rig.revision)
    assert rig.http.dispatch('POST', ROOT+'/test', request, role='gateway')[0] == 202
    assert rig.resolving.wait(4)
    assert rig.service.drain(7)
    assert rig.owner.verification_operation('failed-probe')['state'] == 'failed'
    before, counts = rig.snapshot(), rig.counts()
    with rig.service.management_guard():
        pass
    for method in ('PUT','DELETE'):
        assert rig.request(method)[0] == 503
        assert rig.snapshot() == before, 'WORKER_EXIT_DISCHARGED_PROBE_DEBT'
    for index in range(2):
        error = caught(rig.service.close)
        assert getattr(error,'code',None) == 'model_transport_close_incomplete'
        assert not rig.release.is_set() and any(w.is_alive() for w in rig.workers)
        rig.capture('probe-production-incomplete-'+str(index))
    assert rig.counts() == counts
    rig.release.set()
    assert rig.service.close() is None
    assert not any(w.is_alive() for w in rig.workers)
    rig.capture('probe-production-complete-before-external-join')
    assert rig.counts() == counts


def test_configuration_window_excludes_submit_probe_and_switch(rig):
    entered, release = threading.Event(), threading.Event()
    def pause():
        entered.set()
        assert release.wait(6)
    rig.commit_hook = pause
    writer, results = launch(rig.request)
    assert entered.wait(3)
    counts = rig.counts()
    try:
        revision = rig.owner.provider_for_revision(rig.revision)
        for operation in (lambda:rig.native.probe(revision,'other'), lambda:rig.native.activate(revision),
                          rig.native.deactivate, rig.native.start, rig.service.deactivate):
            assert getattr(caught(operation),'code',None) == 'runtime_busy', 'NATIVE_CROSSED_WRITE_WINDOW'
        assert rig.request(operation='other')[0] == 409
        for cls in ('interactive','alert'):
            value = dict(operation_id='denied-'+cls, runtime_epoch=rig.service.runtime_epoch,
                profile_digest='a'*64, model_revision=rig.revision, capacity_class=cls,
                purpose='investigation', action='start', content='untrusted input',
                facts=[], expected_cursor=None)
            callers = [launch(lambda:rig.service.submit('same-native',value)) for _ in range(2)]
            for caller, _ in callers:
                join(caller)
            denied = callers[0][1][0]
            assert getattr(denied,'code',None) in ('runtime_busy','runtime_unavailable')
            assert callers[1][1][0] is denied, 'same operation lost its refusal owner'
            conflict = caught(lambda:rig.service.submit('other-native',value))
            assert getattr(conflict,'code',None) == 'idempotency_conflict'
        assert rig.counts() == counts
    finally:
        release.set()
        join(writer)
    assert results[0][0] == 200
    assert rig.owner.detail()['configuration_revision'] != rig.revision
    assert rig.native.active_model_revision is None


def test_same_thread_reentry_and_old_management_capability_are_rejected(rig):
    revision = rig.owner.provider_for_revision(rig.revision)
    observed = []
    def reenter():
        for call in (lambda:rig.native.probe(revision,'nested'), rig.native.start,
                     lambda:rig.native.activate(revision), rig.service.deactivate):
            code = getattr(caught(call),'code',None)
            observed.append(code)
            assert code == 'runtime_busy', 'REENTRANT_NATIVE_CROSSED_WRITE_WINDOW'
    rig.commit_hook = reenter
    assert rig.request()[0] == 200
    assert observed == ['runtime_busy']*4
    with rig.service.management_guard() as old:
        pass
    with rig.service.management_guard() as current:
        assert getattr(caught(lambda:old().__enter__()),'code',None) == 'runtime_busy'
        with current():
            assert rig.request(operation='nested')[0] == 409
        assert getattr(caught(lambda:current().__enter__()),'code',None) == 'runtime_busy'
    assert rig.runs == 0


@pytest.mark.parametrize('first', ['close','write'])
def test_close_and_write_permission_have_one_observable_order(rig, first):
    entered, release = threading.Event(), threading.Event()
    before = rig.snapshot()
    def pause():
        entered.set()
        assert release.wait(6)
    if first == 'close':
        rig.start_hook = pause
    else:
        rig.commit_hook = pause
    writer, results = launch(rig.request)
    assert entered.wait(3)
    closer, closed = launch(rig.service.close)
    try:
        deadline = time.monotonic()+3
        while getattr(caught(lambda:rig.native.query('closed')),'code',None) != 'runtime_closed':
            assert time.monotonic() < deadline
        assert closer.is_alive()
    finally:
        release.set()
        join(writer)
        join(closer)
    assert closed == [None]
    if first == 'close':
        assert results[0][0] == 503 and rig.snapshot() == before
    else:
        assert results[0][0] == 200 and rig.owner.mutation_exists('change')
    assert rig.native.active_model_revision is None and rig.runs == 0


def test_preflight_conflict_and_replay_have_no_resource_effect(rig):
    before, counts = rig.snapshot(), rig.counts()
    for changes in (dict(expected_revision='stale'), dict(timeout_seconds=True),
                    dict(endpoint='http://not-allowed.svc/v1'), dict(context_window_tokens=8191),
                    dict(operation_id='seed',model='changed')):
        assert rig.request(**changes)[0] in (400,403,409)
        assert rig.snapshot() == before and rig.counts() == counts
    assert rig.request()[0] == 200
    committed, counts, epoch = rig.snapshot(), rig.counts(), rig.service.runtime_epoch
    rig.cleanup_error = OSError('must not touch replay')
    with rig.service.management_guard():
        assert rig.request()[0] == 200
    assert rig.snapshot() == committed and rig.counts() == counts and rig.service.runtime_epoch == epoch


@pytest.mark.parametrize('method', ['PUT','DELETE'])
def test_configuration_only_commit_is_atomic_and_does_not_enable_model(rig, method):
    with sqlite3.connect(rig.owner.db_path) as db:
        table = 'model_provider_revisions' if method == 'PUT' else 'model_provider_state'
        event = 'INSERT' if method == 'PUT' else 'DELETE'
        db.execute(f"CREATE TRIGGER reject_write BEFORE {event} ON {table} BEGIN SELECT RAISE(ABORT,'external SQLite fault'); END")
    before = rig.snapshot()
    assert rig.request(method)[0] == 503
    assert rig.snapshot() == before and not rig.owner.mutation_exists('change')
    with sqlite3.connect(rig.owner.db_path) as db:
        db.execute('DROP TRIGGER reject_write')
    assert rig.request(method)[0] == 200
    assert rig.owner.mutation_exists('change')
    after, counts = rig.snapshot(), rig.counts()
    assert rig.request(method)[0] == 200
    assert rig.snapshot() == after and rig.counts() == counts
    assert rig.owner.detail()['readiness'] == 'not_ready'
    assert rig.native.active_model_revision is None and rig.runs == 0


def test_final_revision_cas_rejects_without_partial_request_write(rig):
    expected = []
    def concurrent_revision_change():
        with sqlite3.connect(rig.owner.db_path) as db:
            db.execute('DELETE FROM model_provider_state')
        expected.append(rig.snapshot())
    rig.commit_hook = concurrent_revision_change
    status, body = rig.request()
    assert status == 409 and body['error']['code'] == 'revision_conflict'
    assert len(expected) == 1 and rig.snapshot() == expected[0]
    assert not rig.owner.mutation_exists('change') and rig.runs == 0


def test_sqlite_wait_does_not_hold_admission_state_lock(rig):
    entered, release = threading.Event(), threading.Event()
    writer = None
    def blocked_commit():
        entered.set()
        assert release.wait(6)
    rig.commit_hook = blocked_commit
    with sqlite3.connect(rig.owner.db_path) as blocker:
        blocker.execute('BEGIN IMMEDIATE')
        writer, results = launch(rig.request)
        try:
            assert entered.wait(3)
            release.set()
            stopper, stopped = launch(rig.service.begin_shutdown)
            join(stopper)
            assert stopped == [None] and writer.is_alive()
        finally:
            blocker.rollback()
    join(writer)
    assert results[0][0] == 200 and rig.owner.mutation_exists('change')


@pytest.mark.parametrize('phase',['cleanup','history_start'])
def test_retirement_and_history_preparation_also_block_same_thread_reentry(rig, phase):
    revision = rig.owner.provider_for_revision(rig.revision)
    entered = []
    def reenter():
        if entered:
            return
        entered.append(True)
        code = getattr(caught(lambda:rig.native.probe(revision,'prepare-reentry')),'code',None)
        rig.capture('preparation-'+phase)
        assert code=='runtime_busy', 'PREPARATION_ALLOWED_REENTRANT_PROBE'
    if phase=='cleanup':
        rig.cleanup_hook = reenter
    else:
        rig.start_hook = reenter
    assert rig.request()[0]==200
    assert entered==[True] and rig.runs==0 and not rig.transports


def test_commit_between_outer_read_and_guard_replays_without_retirement(rig, monkeypatch):
    from apps.aiops_dsh_runtime import model_provider_repository as repository
    original = repository.connect
    pending, committed = [True], []
    def connection(path):
        db, saw_mutation = original(path), []
        db.set_trace_callback(lambda sql:saw_mutation.append(sql) if 'FROM model_provider_mutations' in sql else None)
        class Context:
            def __enter__(self):
                return db.__enter__()
            def __exit__(self, *args):
                result = db.__exit__(*args)
                if pending[0] and saw_mutation:
                    pending[0] = False
                    response = rig.request()
                    committed.append((response,rig.counts(),rig.service.runtime_epoch,rig.snapshot()))
                return result
        return Context()
    with monkeypatch.context() as patch:
        patch.setattr(repository,'connect',connection)
        assert rig.request()[0]==200
    assert len(committed)==1 and committed[0][0][0]==200
    assert (rig.counts(),rig.service.runtime_epoch,rig.snapshot())==committed[0][1:]
    assert rig.runs==0



def test_management_capability_cannot_cross_threads_or_transfer(rig):
    codes = []
    with rig.service.management_guard() as capability:
        caller, results = launch(lambda:capability().__enter__())
        join(caller)
        assert getattr(results[0],'code',None)=='runtime_busy'
        rig.service.start_management_task(lambda:codes.append(
            getattr(caught(lambda:capability().__enter__()),'code',None)))
    assert rig.service.drain(3) and codes==['runtime_busy']
    with rig.service.management_guard() as current:
        with current():
            assert isinstance(caught(lambda:rig.service.start_management_task(lambda:None)),RuntimeError)
    assert rig.service.drain(0) and rig.runs==0


def test_failed_history_preparation_never_commits_or_replaces_failed_owner(rig):
    before = rig.snapshot()
    def fail_start():
        raise LookupError('external history startup failure')
    rig.start_hook = fail_start
    assert rig.request()[0]==503
    counts = rig.counts()
    rig.start_hook = None
    assert rig.request(operation='again')[0]==503
    assert rig.snapshot()==before and rig.counts()==counts
    assert rig.service.close() is None
    assert rig.service.close() is None
    assert rig.counts()==counts and rig.native.active_model_revision is None
