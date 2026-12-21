"""Actual fixed native SDK, nonce tool, credential relay and model revision seam."""
from __future__ import annotations

import importlib.util
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import threading
import secrets
import time
import uuid

import pytest

from aiops.contracts.dsh_model_provider import ProviderRevision
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_transport import ModelTransport
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig


@pytest.fixture
def managed(tmp_path):
    pytest.importorskip('deepseek_harness')
    location = Path(__file__).parents[1] / 'tests/fixtures/dsh_model_fixture.py'
    spec = importlib.util.spec_from_file_location('readiness_fixture_for_native', location)
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    server = ThreadingHTTPServer(('127.0.0.1', 0), fixture.Handler)
    server.state = fixture.FixtureState(tmp_path / 'model')
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    endpoint = f'http://fixture.readiness.svc.cluster.local:{server.server_port}/v1'
    targets = ApprovedModelTargets([{'endpoint': endpoint, 'endpoint_scope': 'cluster_internal',
                                    'protocol': 'openai-completions'}])
    def transport(revision, targets, **kwargs):
        return ModelTransport(revision, targets, resolver=lambda host, port: ['127.0.0.1'], **kwargs)
    runtime = NativeModelRuntime(DshRuntimeConfig(
        dsh_home=tmp_path / 'dsh', workspace=tmp_path / 'work', runtime_dir=tmp_path / 'runtime',
        extra_patches=(Path(__file__).parents[1] / 'apps/aiops_dsh_runtime/readonly.patch.yml',)),
        targets, transport_factory=transport)
    revision = ProviderRevision('model-revision-1', endpoint, 'cluster_internal',
                                'readiness-model', 15, 'parent-only-synthetic-key')
    try:
        yield runtime, revision, server.state, tmp_path
    finally:
        runtime.close()
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_real_native_probe_proves_tool_nonce_and_uses_separate_storage(managed):
    runtime, revision, state, root = managed
    runtime.start()
    result = runtime.probe(revision, 'native-probe-nonce')
    assert result.ok, result
    assert result.provider_summary == 'native_tool_use_and_nonce_json_verified'
    assert state.stats()['probe_count'] == 2
    assert state.stats()['business_count'] == 0
    assert runtime.active_model_revision is None
    assert list((root / 'dsh').rglob('*.jsonl')) == []
    assert list((root / 'runtime/probes').iterdir()) == []


def test_real_native_activation_and_no_model_history_preserve_revision(managed):
    runtime, revision, state, root = managed
    runtime.start()
    runtime.activate(revision)
    assert state.stats()['count'] == 0
    runtime.dispatch('managed-session', json.dumps({'aiops_input_v1': True,
        'operation_id': 'native-operation', 'model_revision': revision.revision,
        'content': 'Explicit input', 'facts': []}), action='start')
    runtime.wait('managed-session')
    view = runtime.query('managed-session')
    assert view['execution'] == 'completed'
    assert view['model_revision'] == revision.revision
    assert state.stats()['business_count'] == 1
    runtime.deactivate()
    assert runtime.active_model_revision is None
    assert runtime.query('managed-session')['model_revision'] == revision.revision
    assert runtime.query('managed-session', kind='history')['events']
    assert state.stats()['count'] == 1
    assert 'parent-only-synthetic-key' not in (root / 'runtime/dsh-clean-env').read_text()


@pytest.mark.parametrize('status,reason', [(401, 'authentication_failed'), (429, 'rate_limited'),
                                         (503, 'provider_unavailable')])
def test_real_native_probe_uses_trusted_transport_failure_not_provider_text(managed, status, reason):
    runtime, revision, state, root = managed
    (state.root/'control.json').write_text(json.dumps({'status': status}))
    result = runtime.probe(revision, 'error-probe')
    assert result.ok is False
    assert result.reason_code == reason
    assert state.stats()['count'] == 1


@pytest.mark.parametrize('status,reason,invalidates', [(401, 'authentication_failed', True),
    (429, 'rate_limited', False), (503, 'provider_unavailable', False), (200, None, False)])
def test_real_native_completion_records_exact_owner_revision_and_auth_blocks_new_input(managed, status, reason, invalidates):
    from apps.aiops_dsh_runtime.model_provider import ModelProviderConfiguration
    from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository
    from apps.aiops_dsh_runtime.model_provider_crypto import CredentialCipher
    from apps.aiops_dsh_runtime.service import RuntimeService, RuntimeErrorResponse
    runtime, configured, state, root = managed
    owner = ModelProviderConfiguration(ModelProviderRepository(root/'model-provider.db'),
        CredentialCipher(secrets.token_bytes(32), nonce_source=secrets.token_bytes),
        clock=time.time, revision_id=lambda: uuid.uuid4().hex, verification_nonce=lambda: 'owner-probe')
    detail = owner.save({'endpoint': configured.endpoint, 'endpoint_scope': configured.endpoint_scope,
        'model': configured.model, 'timeout_seconds': 15, 'api_key': configured.api_key}, actor_id='admin')
    revision = detail['configuration_revision']
    owner.start_verification(expected_revision=revision, actor_id='admin', operation_id='verify-owner')
    service = RuntimeService(runtime, verify_profile=lambda: 'a'*64, model_provider=owner)
    service.start()
    def verify(candidate, nonce):
        result = runtime.probe(candidate, nonce)
        assert result.ok
        service.activate(candidate)
        return result
    with service.management_guard():
        owner.run_verification_once(verify, operation_id='verify-owner', reclaim=False)
    assert service.health()['ready']
    if status != 200:
        (state.root/'control.json').write_text(json.dumps({'status': status}))
    value = {'operation_id': 'owner-native-input', 'model_revision': revision,
        'purpose': 'chat', 'attachments': [],
        'action': 'start', 'content': 'Explicit native call', 'facts': [], 'expected_cursor': None,
        'runtime_epoch': service.runtime_epoch, 'profile_digest': service.profile_digest}
    assert service.submit('owner-result-session', value)[0] == 202
    assert service.drain(20)
    detail = owner.detail()
    assert detail['configuration_revision'] == revision
    assert detail['availability']['reason_code'] == reason
    assert (detail['verification']['state'] != 'verified') is invalidates
    assert state.stats()['business_count'] == 1
    if invalidates:
        with pytest.raises(RuntimeErrorResponse) as denied:
            service.submit('another-input', {**value, 'operation_id': 'blocked-auth'})
        assert denied.value.status == 503
        assert state.stats()['business_count'] == 1


@pytest.mark.parametrize('change', ['activate', 'deactivate'])
def test_controlled_switch_does_not_mark_sdk_lost_during_health_or_history(tmp_path, change):
    from types import SimpleNamespace
    from apps.aiops_dsh_runtime.service import RuntimeService, RuntimeErrorResponse
    entered, release = threading.Event(), threading.Event()
    class Sdk:
        alive = True
        def __init__(self, config): self.config = config
        def start(self): pass
        def close(self):
            entered.set()
            assert release.wait(2)
        def query(self, native_id, **kwargs):
            return {'native_id': native_id, 'execution': 'not_started', 'last_seq': -1}
    class Transport:
        base_url, marker = 'http://127.0.0.1:1/v1', 'synthetic-marker'
        def __init__(self, *args, **kwargs): pass
        def start(self): pass
        def close(self): pass
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=tmp_path/'home', workspace=tmp_path/'work'),
        SimpleNamespace(require_allowed=lambda *args: None), sdk_factory=Sdk, transport_factory=Transport)
    service = RuntimeService(runtime, verify_profile=lambda: 'a'*64)
    service.start()
    revision = ProviderRevision('rev-switch', 'http://fixture.svc:80/v1', 'cluster_internal', 'm', 10, 'key')
    def switch():
        with service.management_guard():
            getattr(service, change)(revision) if change == 'activate' else service.deactivate()
    thread = threading.Thread(target=switch)
    thread.start()
    try:
        assert entered.wait(1)
        for _ in range(10):
            assert service.health()['ready'] is False
            with pytest.raises(RuntimeErrorResponse) as unavailable:
                service.view('switch-session')
            assert unavailable.value.status == 503
        release.set()
        thread.join(2)
        assert not thread.is_alive()
        assert service.health()['ready'] is True
        assert service.view('switch-session')['execution'] == 'not_started'
        with service.management_guard():
            pass
    finally:
        release.set()
        service.close()


def test_native_per_input_child_durable_settlement_and_once_resume(tmp_path, monkeypatch):
    """New S8a delta: two inputs, two writer children, one stable native Session."""
    import os
    import subprocess
    from dataclasses import replace

    from test_dsh_input_delivery import admission_case
    from test_dsh_native_lifetime_integration import config, local_model
    from test_dsh_runtime_service import input_for

    from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
    from apps.aiops_dsh_runtime.service import RuntimeService

    # Reuse only the existing deterministic model fixture implementation; this
    # selector does not run any accepted D0 test or shared-store probe.
    model = local_model.__wrapped__(tmp_path)
    endpoint, calls, _, release = next(model)
    _, _, deliveries, owner = admission_case(tmp_path)
    base = replace(config(tmp_path, endpoint), initialize_model=False)
    root = NativeRoot.acquire(base.dsh_home)
    approved = endpoint.replace('127.0.0.1', 's8a-controlled.svc.cluster.local')
    # Provider owns the same exact revision but the endpoint is a controlled
    # local seam; no real model credential or shared DB participates.
    revision = replace(owner.provider_for_new_job(), endpoint=approved, endpoint_scope='cluster_internal', model='d0-model')
    targets = ApprovedModelTargets([{'endpoint': approved, 'endpoint_scope': 'cluster_internal', 'protocol': 'openai-completions'}])
    children, popen = [], subprocess.Popen
    def observe(args, *a, **kw):
        child = popen(args, *a, **kw)
        if Path(args[0]).name == 'dsh-clean-env':
            children.append(child)
            with (tmp_path / 'native-created.jsonl').open('a') as stream:
                stream.write(json.dumps({'pid': child.pid, 'parent': os.getpid(), 'wrapper': str(args[0])}) + '\n')
        return child
    monkeypatch.setattr(subprocess, 'Popen', observe)
    runtime = NativeModelRuntime(base, targets, native_root=root,
        transport_factory=lambda revision, targets, **kw: ModelTransport(revision, targets,
            resolver=lambda *_: ['127.0.0.1'], **kw))
    service = RuntimeService(runtime, verify_profile=lambda: 'a' * 64, model_provider=owner, image_receipts=deliveries)
    try:
        service.start()
        service.activate(revision)
        value = {**input_for(service), 'purpose': 'chat', 'facts': [], 'attachments': []}
        assert service.submit('native-1', value)[0] == 202
        assert service.drain(10)
        first = deliveries.lookup_operation(value['operation_id'])
        assert first['provider_applied'] == first['quiesced'] == 1
        assert len(calls) == 1 and len(children) == 3  # startup history, activated history, first writer
        assert children[-1].wait(timeout=3) == 0
        history = service.history('native-1')['events']
        view = service.view('native-1')
        assert view['execution'] == 'completed' and view['result']['text'] == 'D0_INITIAL'
        for _ in range(2):
            assert service.view('native-1')['result'] == view['result']
        assert len(calls) == 1
        continuation = {**value, 'operation_id': 'operation-2', 'action': 'continue',
                        'expected_cursor': view['cursor'], 'content': 'D0_CONTINUE'}
        assert service.submit('native-1', continuation)[0] == 202
        assert service.drain(10)
        second = deliveries.lookup_operation('operation-2')
        assert second['child_generation'] != first['child_generation']
        assert second['provider_applied'] == second['quiesced'] == 1
        assert second['before_seq'] == view['turn_end_seq']
        assert len(children) == 4 and children[-1].wait(timeout=3) == 0 and len(calls) == 2
        assert service.view('native-1')['result']['text'] == 'D0_RESUMED'
        assert service.history('native-1')['events'][:len(history)] == history
        service.close()
        assert all(child.wait(timeout=3) == 0 for child in children)
        assert root.close()
        (tmp_path / 'execution-result.json').write_text(json.dumps({'pids': [p.pid for p in children],
            'waits': [p.returncode for p in children], 'model_requests': len(calls),
            'first_generation': first['child_generation'], 'second_generation': second['child_generation'],
            'forced_stop': False, 'flush': 'unknown'}))
    finally:
        release.set()
        try:
            service.close()
        finally:
            forced = []
            for child in children:
                if child.poll() is None:
                    child.kill()
                    forced.append(child.pid)
                child.wait(timeout=3)
            (tmp_path / 'execution-cleanup.json').write_text(json.dumps({'forced': forced,
                'waits': [p.returncode for p in children], 'root_closed': root.close()}))
            try: next(model)
            except StopIteration: pass
