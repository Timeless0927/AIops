"""Existing Host owner selection, without model calls or browser state."""
from contextlib import contextmanager
import threading
from types import SimpleNamespace

import pytest

from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig
from apps.aiops_dsh_runtime.web_routing import HostWebEndpoint, WebRouteError
from test_dsh_native_execution import identity


@contextmanager
def runtime_case(tmp_path):
    sdks = []
    entered, release = threading.Event(), threading.Event()
    hooks = {}

    class Sdk:
        alive, quiesced, client = True, False, object()

        def __init__(self, config):
            self.config = config
            self.endpoint = HostWebEndpoint(f'http://127.0.0.1:{31000 + len(sdks)}',
                                            100 + len(sdks), f'lease-{len(sdks)}')
            sdks.append(self)

        def start(self):
            if 'start' in hooks:
                hooks['start']()

        def web_endpoint(self):
            return self.endpoint

        def close(self):
            if 'close' in hooks:
                hooks['close']()
            self.quiesced = True
            self.alive = False

    target = {'endpoint': 'https://fixture.example.test/v1', 'endpoint_scope': 'external',
              'protocol': 'openai-completions'}
    from aiops.contracts.dsh_model_provider import ProviderRevision
    revision = ProviderRevision('revision', target['endpoint'], 'external', 'model', 10, 'synthetic')
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=tmp_path/'home', workspace=tmp_path/'work'),
        ApprovedModelTargets([target]), sdk_factory=Sdk, transport_factory=lambda *args, **kwargs:
        SimpleNamespace(start=lambda: None, close=lambda: None, base_url='http://127.0.0.1:1/v1', marker='synthetic'),
        tool_proxy_factory=lambda _: SimpleNamespace(patch=lambda: tmp_path/'proxy.yml',
            attach=lambda _: None, detach=lambda: None, unbind=lambda: None))
    try:
        runtime.activate(revision)
        yield runtime, sdks, hooks, entered, release
    finally:
        release.set()
        hooks.clear()
        runtime.close()


def route(runtime, native_id='native', generation=None, epoch='epoch'):
    return runtime.web_route(runtime_epoch=epoch, native_id=native_id, child_generation=generation)


def test_cold_live_retire_next_generation_observes_exact_owner_without_creating_any(tmp_path):
    with runtime_case(tmp_path) as (runtime, sdks, _, _, _):
        cold = route(runtime)
        assert cold.owner_kind == 'history' and cold.endpoint == sdks[0].endpoint
        shell = route(runtime, None)
        assert shell.endpoint == cold.endpoint and shell.child_generation != cold.child_generation
        first = identity()
        runtime.prepare_input(first)
        live = route(runtime)
        assert live.owner_kind == 'input' and live.endpoint == sdks[1].endpoint
        assert live.child_generation == first['child_generation'] and live.runtime_epoch == first['runtime_epoch']
        assert route(runtime, None) == shell
        assert route(runtime, 'other').owner_kind == 'history'
        with pytest.raises(WebRouteError) as stale:
            route(runtime, generation=cold.child_generation)
        assert stale.value.code == 'web_route_stale'
        with pytest.raises(WebRouteError):
            route(runtime, epoch='old-epoch')
        assert runtime.retire_input(first) is True
        assert route(runtime).endpoint == cold.endpoint
        assert route(runtime).child_generation != cold.child_generation
        with pytest.raises(WebRouteError):
            route(runtime, generation=cold.child_generation)
        with pytest.raises(WebRouteError):
            route(runtime, generation=live.child_generation)
        second = identity('input-b', 'child-b')
        runtime.prepare_input(second)
        assert route(runtime).child_generation == 'child-b'
        assert route(runtime).endpoint != live.endpoint
        assert route(runtime, 'other').endpoint == cold.endpoint
        assert len(sdks) == 3
        runtime.retire_input(second)
        old_routes = [route(runtime, sid) for sid in (None, 'native', 'other')]
        runtime.deactivate()  # Replace the history Host through its public lifecycle.
        for old in old_routes:
            assert route(runtime, old.native_id).endpoint != old.endpoint
            with pytest.raises(WebRouteError) as stale:
                route(runtime, old.native_id, old.child_generation)
            assert stale.value.code == 'web_route_stale'
        assert len(sdks) == 4


def test_pending_and_failed_input_never_falls_back_to_readable_history(tmp_path):
    with runtime_case(tmp_path) as (runtime, sdks, hooks, entered, release):
        def hold():
            entered.set()
            assert release.wait(3)
            raise OSError('controlled start failure')
        hooks['start'] = hold
        errors = []
        def prepare():
            try:
                runtime.prepare_input(identity())
            except OSError as error:
                errors.append(error)
        worker = threading.Thread(target=prepare)
        worker.start()
        try:
            assert entered.wait(1)
            for _ in range(2):
                with pytest.raises(WebRouteError) as unavailable:
                    route(runtime)
                assert unavailable.value.code == 'web_route_unavailable'
                assert route(runtime, 'other').owner_kind == 'history'
        finally:
            release.set(); worker.join(3)
        assert not worker.is_alive() and len(errors) == 1
        with pytest.raises(WebRouteError):
            route(runtime)
        assert len(sdks) == 2


def test_closing_invalidates_before_cleanup_finishes_without_pinning_child(tmp_path):
    with runtime_case(tmp_path) as (runtime, sdks, hooks, entered, release):
        runtime.prepare_input(identity())
        live = route(runtime)
        def hold():
            entered.set()
            assert release.wait(3)
        hooks['close'] = hold
        result = []
        worker = threading.Thread(target=lambda: result.append(runtime.retire_input(identity())))
        worker.start()
        try:
            assert entered.wait(1)
            with pytest.raises(WebRouteError) as unavailable:
                route(runtime, generation=live.child_generation)
            assert unavailable.value.code == 'web_route_unavailable'
            assert route(runtime, None).owner_kind == 'history'
        finally:
            release.set(); worker.join(3)
        assert not worker.is_alive() and result == [True] and sdks[1].quiesced


def test_dead_sdk_and_closed_runtime_do_not_publish_old_binding(tmp_path):
    with runtime_case(tmp_path) as (runtime, sdks, _, _, _):
        runtime.prepare_input(identity())
        live = route(runtime)
        sdks[-1].alive = False
        with pytest.raises(WebRouteError):
            route(runtime, generation=live.child_generation)
        assert route(runtime, 'other').owner_kind == 'history'
        runtime.close()
        with pytest.raises(WebRouteError):
            route(runtime, None)


@pytest.mark.parametrize('origin', ['http://0.0.0.0:80', 'http://example.test:80',
    'https://127.0.0.1:80', 'http://127.0.0.1:0', 'http://127.0.0.1:80/path',
    'http://user@127.0.0.1:80', 'http://127.0.0.1:80?port=81'])
def test_endpoint_rejects_non_bound_loopback_origin(origin):
    with pytest.raises(ValueError):
        HostWebEndpoint(origin, 42, 'lease')


def test_model_probe_never_enters_route_index(tmp_path):
    from test_dsh_probe_diagnostics import probe_runtime
    runtime, revision, _ = probe_runtime(tmp_path, 'success')
    original, observations = runtime._sdk_factory, []
    def factory(config):
        sdk = original(config)
        start = sdk.start
        def observe():
            start()
            with pytest.raises(WebRouteError):
                route(runtime, 'model-probe-session')
            observations.append(config.profile)
        sdk.start = observe
        return sdk
    runtime._sdk_factory = factory
    try:
        assert runtime.probe(revision, 'local-probe').ok
        assert observations == ['sdk-minimal']
        with pytest.raises(WebRouteError):
            route(runtime)
    finally:
        runtime.close()


def test_explicit_stop_revokes_route_but_keeps_execution_owned(tmp_path):
    with runtime_case(tmp_path) as (runtime, sdks, hooks, _, _):
        runtime.prepare_input(identity())
        runtime.stop_input(identity())
        with pytest.raises(WebRouteError) as unavailable:
            route(runtime)
        assert unavailable.value.code == 'web_route_unavailable'
        assert not sdks[-1].quiesced
        with pytest.raises(RuntimeError):
            runtime.prepare_input(identity('replacement', 'replacement-child'))
        assert runtime.retire_input(identity()) is True
        assert route(runtime).owner_kind == 'history'
