"""Probe resources belong to real Native Execution, through external seams only."""
from contextlib import contextmanager
from dataclasses import replace
import json
import os
import threading
import time

import pytest

from dsh_transport_io import OwnedTransportIO
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_transport import ModelTransport
from apps.aiops_dsh_runtime.model_provider_http import ModelProviderHTTPAdapter
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshRuntimeError, DshSdkAdapter
from apps.aiops_dsh_runtime.service import RuntimeService
from aiops.contracts.dsh_model_provider import ProviderRevision
from tests.model_provider_support import build_test_model_provider

ROOT = '/internal/v1/model-provider'
TARGET = dict(endpoint='http://probe-owned.svc:49152/v1', endpoint_scope='cluster_internal',
              protocol='openai-completions')
REVISION = ProviderRevision('probe-owned', TARGET['endpoint'], TARGET['endpoint_scope'],
                            'owned-model', 10, 'synthetic-parent-key')


class ExternalAbort(BaseException):
    pass


def caught(operation):
    try:
        operation()
    except BaseException as error:
        return error
    return None


def contains(error, expected, seen=None):
    seen = set() if seen is None else seen
    if error is expected:
        return True
    if error is None or id(error) in seen:
        return False
    seen.add(id(error))
    children = list(error.exceptions) if isinstance(error, BaseExceptionGroup) else []
    return any(contains(child, expected, seen) for child in
               [*children, error.__cause__, error.__context__])


def launch(operation):
    errors, results = [], []
    def run():
        try:
            results.append(operation())
        except BaseException as error:
            errors.append(error)
    worker = threading.Thread(target=run)
    worker.start()
    return worker, errors, results


def joined(worker):
    worker.join(6)
    assert not worker.is_alive(), 'real caller/worker did not stop'


class Harness:
    def __init__(self, evidence):
        self.evidence = evidence
        self.client = self
        self.closes = 0

    def start(self):
        self.evidence.boundary('hstart')
        if self.evidence.mode == 'sdk_failure':
            raise self.evidence.start_error

    def close(self):
        self.closes += 1
        if self.evidence.mode == 'sdk_failure' and not self.evidence.cleanup_allowed:
            if self.evidence.close_kind == 'false':
                return False
            raise self.evidence.close_error

    def start_session(self, identifier):
        return self

    def run(self, content, **kwargs):
        evidence = self.evidence
        evidence.runs += 1
        if evidence.reenter:
            evidence.reenter = False
            sizes = len(evidence.sdks), len(evidence.transports)
            for operation in (lambda: evidence.runtime.probe(REVISION, "nested"),
                              lambda: evidence.runtime.activate(REVISION)):
                error = caught(operation)
                evidence.reentries.append((getattr(error, "code", None),
                    sizes == (len(evidence.sdks), len(evidence.transports))))
        evidence.boundary('run')
        if evidence.mode == 'resolver':
            transport = evidence.transports[-1]
            body = b'{"model":"owned-model","messages":[]}'
            wire = (f'POST /v1/chat/completions HTTP/1.1\r\n'
                    f'Host: {transport.base_url.split("/")[2]}\r\n'
                    f'Authorization: Bearer {transport.marker}\r\n'
                    f'Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n').encode() + body
            evidence.io.enqueue(wire)
            assert evidence.resolving.wait(4), 'real resolver did not enter'
        raise ValueError('external failure-only session; no native terminal')


class ExternalEvidence:
    def __init__(self, path, *, mode=None, boundary=None, close_kind='exception'):
        self.path, self.mode, self.selected = path, mode, boundary
        self.close_kind, self.cleanup_allowed = close_kind, False
        self.entered, self.release, self.resolving = (threading.Event() for _ in range(3))
        self.resolver_release = threading.Event()
        self.sdks, self.transports, self.harnesses, self.workers = [], [], [], []
        self.socket_closes, self.runs = [], 0
        self.reenter, self.reentries, self.pipe_identities = False, [], []
        self.start_error = LookupError('external startup failure')
        self.close_error = (ExternalAbort('external cleanup abort') if close_kind == 'base'
                            else OSError('external cleanup failure'))
        self.io = OwnedTransportIO()
        original_socket, original_fqdn = self.io.socket, self.io.getfqdn
        def socket(family, kind):
            resource = original_socket(family, kind)
            close, bind = resource.close, resource.bind
            def bound(address):
                result = bind(address)
                for fd in resource.pipe:
                    stat = os.fstat(fd)
                    self.pipe_identities.append((fd, stat.st_dev, stat.st_ino))
                return result
            resource.bind = bound
            def cleanup():
                if resource.pipe is not None:
                    self.socket_closes.append(resource)
                    if self.mode == 'transport_failure' and not self.cleanup_allowed:
                        raise self.close_error
                return close()
            resource.close = cleanup
            return resource
        def fqdn(host):
            if self.mode == 'transport_failure':
                raise self.start_error
            return original_fqdn(host)
        self.io.socket, self.io.getfqdn = socket, fqdn
        self.targets = ApprovedModelTargets([TARGET])
        binary = path / 'never-execute-dsh'
        binary.write_text('owned text, never execute\n')
        config = DshRuntimeConfig(dsh_home=path/'home', workspace=path/'work',
                                 runtime_dir=path/'runtime', dsh_bin=binary)
        self.runtime = NativeModelRuntime(config, self.targets,
                                          sdk_factory=self.sdk, transport_factory=self.transport)

    def boundary(self, phase):
        if phase == self.selected:
            self.entered.set()
            assert self.release.wait(8), 'external boundary was not released'

    def sdk(self, config):
        def factory(**kwargs):
            harness = Harness(self)
            self.harnesses.append(harness)
            self.boundary('hconstruct')
            return harness
        sdk = DshSdkAdapter(config, harness_factory=factory,
                            version_provider=lambda name: '0.2.1rc2')
        self.sdks.append(sdk)
        return sdk

    def transport(self, revision, approved, **kwargs):
        def resolver(host, port):
            if self.mode == 'resolver':
                self.resolving.set()
                assert self.resolver_release.wait(12), 'resolver was not released'
            return ['127.0.0.1']
        def start(worker):
            self.workers.append(worker)
            worker.start()
        transport = ModelTransport(revision, approved, resolver=resolver,
            socket_io=self.io, start_thread=start, **kwargs)
        self.transports.append(transport)
        return transport

    def capture(self, label):
        snapshot = dict(label=label, resolver_released=self.resolver_release.is_set(),
            external_released=self.release.is_set(), sdks=[id(x) for x in self.sdks],
            transports=[id(x) for x in self.transports], closes=len(self.socket_closes),
            harness_closes=[x.closes for x in self.harnesses], runs=self.runs,
            active_revision=self.runtime.active_model_revision,
            threads=[dict(name=t.name, ident=t.ident, alive=t.is_alive(), kind=type(t).__name__)
                     for t in threading.enumerate()], fds=[])
        for name in os.listdir('/dev/fd'):
            try:
                stat = os.fstat(int(name))
                snapshot['fds'].append([name, stat.st_dev, stat.st_ino, stat.st_mode])
            except OSError:
                pass
        (self.path / (label + '.json')).write_text(json.dumps(snapshot, indent=2))
        return snapshot

    def canary(self):
        sdk = self.sdks[-1]
        requests = sdk.config.resolved_runtime_dir / 'native-history' / 'requests'
        requests.mkdir(parents=True, exist_ok=True)
        path = requests / 'request-canary.json'
        path.write_text('{}')
        return path

    def denied(self):
        sizes = len(self.sdks), len(self.transports), self.runs
        for operation in (lambda: self.runtime.probe(REVISION, 'no-retry'),
                          lambda: self.runtime.activate(REVISION)):
            error = caught(operation)
            assert isinstance(error, DshRuntimeError) and error.code == 'runtime_unavailable'
        assert (len(self.sdks), len(self.transports), self.runs) == sizes
        assert self.runtime.active_model_revision is None

    def retry_transport(self, owner):
        for number in range(2):
            canary = self.canary() if self.sdks else None
            previous = len(self.socket_closes)
            error = caught(owner.close)
            self.capture('incomplete-' + str(number))
            assert getattr(error, 'code', None) == 'model_transport_close_incomplete', 'PROBE_OWNER_LOST_TRANSPORT'
            assert error.status == 503 and len(self.socket_closes) > previous
            assert not self.resolver_release.is_set()
            if canary:
                assert not canary.exists(), 'same default history was not closed'
                assert self.sdks[-1].config.workspace.exists(), 'unresolved probe root was removed'
        self.resolver_release.set()
        assert owner.close() is None
        self.capture('production-retry-complete')
        assert not any(t.is_alive() for t in self.workers), 'production close did not join workers'


    def released(self):
        assert all(resource.released for resource in self.io.sockets)
        for fd, device, inode in self.pipe_identities:
            try:
                stat = os.fstat(fd)
            except OSError:
                continue
            assert (stat.st_dev, stat.st_ino) != (device, inode), 'same owned pipe still open'


@contextmanager
def assembly(path, **kwargs):
    before = set(threading.enumerate())
    path.mkdir(parents=True, exist_ok=True)
    evidence = ExternalEvidence(path, **kwargs)
    try:
        yield evidence
    finally:
        evidence.release.set()
        evidence.resolver_release.set()
        evidence.cleanup_allowed = True
        caught(evidence.runtime.close)
        # Parent-red cleanup only: external handles are not production proof.
        for resource in [*evidence.sdks, *evidence.transports]:
            caught(resource.close)
        for worker in set(evidence.workers) | evidence.io.threads:
            if worker is not threading.current_thread():
                joined(worker)
        evidence.io.close()
        evidence.released()
        assert not (set(threading.enumerate()) - before)


def test_pure_rejection_before_acquisition_does_not_poison_runtime(tmp_path):
    with assembly(tmp_path) as e:
        for revision in (replace(REVISION, endpoint='http://not-approved.svc/v1'),
                         replace(REVISION, api_key='')):
            assert caught(lambda: e.runtime.probe(revision, 'rejected')) is not None
            assert not e.sdks and not e.transports and not e.io.sockets
        for number in range(2):
            e.reenter = number == 1
            result = e.runtime.probe(REVISION, 'failure-only')
            assert not result.ok
            assert not list((tmp_path/'runtime/probes').iterdir())
        assert e.reentries == [("runtime_busy", True), ("runtime_busy", True)]
        assert e.runs == 2 and len(e.sdks) == len(e.transports) == 2
        assert not (tmp_path/'home').exists(), 'probe contaminated business home'


def test_transport_start_failure_before_sdk_construction_is_retained(tmp_path):
    with assembly(tmp_path, mode='transport_failure') as e:
        error = caught(lambda: e.runtime.probe(REVISION, 'transport-failure'))
        assert error is not None and not e.sdks and len(e.transports) == 1
        assert contains(error, e.start_error), 'origin of acquisition failure was lost'
        previous = len(e.socket_closes)
        again = caught(e.runtime.close)
        e.capture('transport-retry')
        assert getattr(again, 'code', None) == 'model_transport_close_incomplete', 'PROBE_OWNER_LOST_PARTIAL_START'
        assert len(e.socket_closes) > previous
        assert len(e.transports) == 1
        e.cleanup_allowed = True
        assert e.runtime.close() is None
        e.released()


@pytest.mark.parametrize('close_kind', ['exception', 'base', 'false'])
def test_sdk_start_failure_retains_returned_sdk_and_attempts_transport(tmp_path, close_kind):
    with assembly(tmp_path, mode='sdk_failure', close_kind=close_kind) as e:
        error = caught(lambda: e.runtime.probe(REVISION, 'sdk-failure'))
        e.capture('sdk-failed')
        assert error is not None, 'SDK_CLEANUP_FAILURE_WAS_SWALLOWED'
        assert contains(error, e.start_error)
        assert error is not e.close_error
        assert error.__cause__ is not None and e.close_error.__cause__ is None
        assert e.socket_closes, 'SDK failure skipped transport cleanup'
        e.denied()
        for number in range(2):
            canary, previous = e.canary(), e.harnesses[0].closes
            assert caught(e.runtime.close) is not None, 'PROBE_OWNER_LOST_SDK'
            e.capture('sdk-retry-' + str(number))
            assert e.harnesses[0].closes > previous and not canary.exists()
            assert e.sdks[0].config.workspace.exists()
        assert len(e.sdks) == len(e.transports) == len(e.harnesses) == 1
        e.cleanup_allowed = True
        assert e.runtime.close() is None
        assert not e.sdks[0].config.workspace.exists()
        e.capture("sdk-production-retry-complete")


def test_probe_transport_cleanup_failure_retries_same_resources(tmp_path):
    with assembly(tmp_path, mode='resolver') as e:
        error = caught(lambda: e.runtime.probe(REVISION, 'resolver-failure'))
        assert error is not None
        e.capture('probe-incomplete')
        e.denied()
        e.retry_transport(e.runtime)
        assert len(e.sdks) == len(e.transports) == 1
        assert e.harnesses[0].closes == 1, 'released harness should not be reclosed'


@pytest.mark.parametrize('boundary', ['hconstruct', 'hstart', 'run'])
def test_close_racing_probe_acquisition_or_run_never_loses_owner(tmp_path, boundary):
    with assembly(tmp_path, boundary=boundary) as e:
        probe, errors, results = launch(lambda: e.runtime.probe(REVISION, 'race-failure'))
        closer = None
        try:
            assert e.entered.wait(4)
            closer, close_errors, _ = launch(e.runtime.close)
            deadline = time.monotonic() + 3
            while True:
                error = caught(lambda: e.runtime.query('closed-observation'))
                if getattr(error, 'code', None) == 'runtime_closed':
                    break
                assert time.monotonic() < deadline, 'close was not publicly observed'
            e.capture('closed-before-release')
            assert probe.is_alive() and not e.release.is_set()
            e.release.set()
            joined(probe)
            joined(closer)
            assert not close_errors and not results
            assert len(errors) == 1 and getattr(errors[0], 'code', None) == 'runtime_closed', 'LATE_PROBE_CONTINUED_AFTER_CLOSE'
            assert e.runs == (1 if boundary == 'run' else 0)
            assert e.runtime.active_model_revision is None
            assert len(e.sdks) == len(e.transports) == 1
            assert not e.sdks[0].config.workspace.exists()
            e.capture('production-close-complete')
        finally:
            e.release.set()
            joined(probe)
            if closer:
                joined(closer)


def test_management_worker_exit_does_not_discharge_probe_cleanup(tmp_path):
    key = tmp_path / "provider.key"
    key.write_bytes(b"k" * 32)
    owner = build_test_model_provider(tmp_path/"provider.db", key)
    detail = owner.save(dict(endpoint=TARGET['endpoint'], endpoint_scope=TARGET['endpoint_scope'],
        model='owned-model', timeout_seconds=10, api_key='synthetic-parent-key'), actor_id='admin')
    revision = detail['configuration_revision']
    with assembly(tmp_path/'execution', mode='resolver') as e:
        service = RuntimeService(e.runtime, verify_profile=lambda: 'a'*64, model_provider=owner)
        http = ModelProviderHTTPAdapter(owner, management_guard=service.management_guard,
            start_management_task=service.start_management_task, probe=e.runtime.probe,
            activate=service.activate, deactivate=service.deactivate,
            runtime_state=service.runtime_state, approved_targets=e.targets)
        payload = dict(actor_id='admin', operation_id='probe-cleanup-failure', expected_revision=revision)
        assert http.dispatch('POST', ROOT+'/test', payload, role='gateway')[0] == 202
        deadline = time.monotonic() + 7
        while True:
            status, view = http.dispatch('GET', ROOT, None, role='gateway')
            assert status == 200
            if view['model_provider']['verification']['state'] == 'failed' and service.drain(.02):
                break
            assert time.monotonic() < deadline, 'management worker did not finish durably'
        counts = len(e.sdks), len(e.transports), e.runs
        assert http.dispatch('POST', ROOT+'/test', payload, role='gateway')[0] == 202
        assert (len(e.sdks), len(e.transports), e.runs) == counts
        e.capture('management-done-resource-incomplete')
        e.retry_transport(service)
        assert (len(e.sdks), len(e.transports), e.runs) == counts
