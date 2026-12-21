"""Runtime grant publication, trusted Host assembly and signed HTTP contracts."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
import json
from pathlib import Path
import stat
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from apps.aiops_dsh_runtime.web_access.grants import (
    AtomicGrantPublisher, HostWebAccess, WebGrants,
)
from apps.aiops_dsh_runtime.native_history import NativeHistoryBridge
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.sdk_adapter import DshSdkAdapter
from test_dsh_sdk_adapter_lifecycle import Rig
from test_dsh_native_execution import identity
from test_dsh_runtime_web_route_http import mounted
from test_dsh_runtime_history import IpcClient


def grant(actor='alice', rev=1, *, until=110, native='own'):
    return {'actor': actor, 'rev': rev, 'validUntil': until,
            'sessions': [{'nativeId': native, 'title': 'Synthetic', 'withheld': []}]}


def test_atomic_snapshot_keeps_both_actors_and_commits_only_after_replace(tmp_path, monkeypatch):
    from apps.aiops_dsh_runtime.web_access import grants
    publisher = AtomicGrantPublisher(tmp_path/'access')
    updates = WebGrants(clock=lambda: 100, publish=publisher)
    assert json.loads(publisher.grants_file.read_text()) == {}
    original_replace = grants.os.replace
    replacements = []
    def replace_file(source, target):
        assert Path(source).parent == Path(target).parent
        assert stat.S_IMODE(Path(source).stat().st_mode) == 0o600
        replacements.append(json.loads(Path(target).read_text()))
        original_replace(source, target)
    monkeypatch.setattr(grants.os, 'replace', replace_file)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(updates.update, [grant(), grant('bob', native='bob-own')])) == [
            {'accepted': True}, {'accepted': True}]
    expected = {'alice': grant(), 'bob': grant('bob', native='bob-own')}
    assert json.loads(publisher.grants_file.read_text()) == expected
    assert replacements[0] == {} and len(replacements[1]) == 1
    assert stat.S_IMODE(publisher.grants_file.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(publisher.grants_file.stat().st_mode) == 0o600
    def fail(*_): raise OSError('controlled replace failure')
    monkeypatch.setattr(grants.os, 'replace', fail)
    with pytest.raises(OSError): updates.update(grant(rev=3))
    assert json.loads(publisher.grants_file.read_text()) == expected
    assert list(publisher.grants_file.parent.iterdir()) == [publisher.grants_file]
    monkeypatch.setattr(grants.os, 'replace', replace_file)
    # Revision 2 must still be accepted: failed rev3 committed neither owner.
    updates.update(grant(rev=2, native='new'))
    assert json.loads(publisher.grants_file.read_text()) == {**expected, 'alice': grant(rev=2, native='new')}
    restarted = AtomicGrantPublisher(publisher.grants_file.parent)
    assert json.loads(restarted.grants_file.read_text()) == {}


def test_all_host_admissions_refresh_one_snapshot_before_first_request(tmp_path):
    publisher = AtomicGrantPublisher(tmp_path/'access')
    key = publisher.grants_file.parent/'key'
    key.write_bytes(b'k'*32); key.chmod(0o600)
    config = {'keyFile': str(key), 'grantsFile': str(publisher.grants_file)}
    now = [100]
    updates = WebGrants(clock=lambda: now[0], publish=publisher)
    process = subprocess.Popen(['node', 'tests/dsh_runtime_web_grants_contract.mjs'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    def send(action, **value):
        process.stdin.write(json.dumps({'action': action, **value})+'\n'); process.stdin.flush()
        result = json.loads(process.stdout.readline())
        assert 'error' not in result, result
        return result
    def admit(name, actor='alice', rev=1):
        return send('admit', name=name, actor=actor, rev=rev, keyFile=str(key))
    try:
        for name in ('history', 'input-a'):
            assert send('host', name=name, config=config) == {'ready': True}
        assert admit('history')['status'] == 401
        updates.update(grant()); updates.update(grant('bob', native='bob-own'))
        assert admit('history')['sessions'] == ['own']
        assert admit('input-a', 'bob')['sessions'] == ['bob-own']
        send('host', name='input-b', config=config)
        updates.update(grant(rev=2, native='latest'))  # Child exists, first admit has not run.
        for name in ('history', 'input-a', 'input-b'):
            assert admit(name, rev=2)['sessions'] == ['latest']
        assert admit('input-b', 'bob')['sessions'] == ['bob-own']
        publisher.grants_file.write_text('{broken')
        assert admit('input-a', rev=2)['status'] == 401
        assert admit('input-a', rev=2)['aborted'] > 0
        updates.update(grant(rev=3, native='repaired'))
        assert admit('input-a', rev=3)['sessions'] == ['repaired']
        now[0] = 111; send('time', now=111)
        for name in ('history', 'input-a', 'input-b'):
            assert admit(name, rev=3)['status'] == 401
        for bad in (grant(rev=4, until=111), grant(rev=4, until=127)):
            with pytest.raises(ValueError): updates.update(bad)
        assert send('close') == {'closed': True}
    finally:
        process.stdin.close(); process.wait(timeout=3)
        error = process.stderr.read(); process.stdout.close(); process.stderr.close()
    assert process.returncode == 0, error


def test_signed_resolve_needs_no_principal_mount_requires_it_and_write_failure_is_503(tmp_path, monkeypatch):
    from apps.aiops_dsh_runtime.web_access import grants
    publisher = AtomicGrantPublisher(tmp_path/'access')
    with mounted(tmp_path) as (_, _, server, router, _, request, resolve, calls, _):
        server.web_grants = WebGrants(clock=lambda: 100, publish=publisher)
        path = router.prefix+'/grants'
        def publish(value): return request(path, json.dumps(value).encode(), method='POST')
        assert publish(grant())[0] == 200
        descriptor = resolve('native')
        assert request(router.mount(descriptor))[0] == 401 and not calls
        monkeypatch.setattr(grants.os, 'replace', lambda *_: (_ for _ in ()).throw(OSError('fixture')))
        assert publish(grant(rev=3))[0] == 503
        assert json.loads(publisher.grants_file.read_text()) == {'alice': grant()}
        monkeypatch.undo()
        assert publish(grant(rev=2))[0] == 200
        assert resolve('native') == descriptor


def test_runtime_sdk_and_bridge_install_same_access_paths_for_history_and_two_inputs(tmp_path):
    from aiops.contracts.dsh_model_provider import ProviderRevision
    publisher = AtomicGrantPublisher(tmp_path/'runtime/native-history/web-access')
    key = publisher.grants_file.parent/'key'
    key.write_bytes(b'k'*32); key.chmod(0o600)
    access = HostWebAccess(key, publisher.grants_file)
    rig = Rig(tmp_path)
    config = replace(rig.config, profile='aiops-web')
    patches, peers = [], []
    def sdk_factory(config, **options):
        def harness_factory(**kwargs):
            history_patch = next(Path(p) for p in kwargs['patches'] if Path(p).name == 'history.patch.yml')
            rows = yaml.safe_load(history_patch.read_text())[0]['insert']
            access_row = next(r for r in rows if r['id'] == 'aiops-web-access')
            patches.append((config, access_row))
            query = next(r for r in rows if r['id'] == 'aiops-runtime-native-history-query')
            peer = IpcClient(Path(query['config']['requestDir']), result={
                'native_id': 'aiops-host-endpoint', 'origin': 'http://127.0.0.1:4321', 'pid': 4242})
            peers.append(peer)
            harness = rig.factory(**kwargs)
            harness.connection = SimpleNamespace(_proc=SimpleNamespace(pid=4242, poll=lambda: None),
                start=lambda: None, request=lambda *a, **k: None, subscribe_notifications=peer.subscribe_notifications)
            return harness
        adapter = DshSdkAdapter(config, harness_factory=harness_factory,
            version_provider=lambda _: '0.2.1rc2', **options)
        rig.adapters.append(adapter)
        return adapter
    target = {'endpoint': 'https://fixture.example.test/v1', 'endpoint_scope': 'external',
              'protocol': 'openai-completions'}
    runtime = NativeModelRuntime(config, ApprovedModelTargets([target]), sdk_factory=sdk_factory,
        web_access=access, tool_proxy_factory=lambda _: None, transport_factory=lambda *a, **k:
        SimpleNamespace(start=lambda: None, close=lambda: None,
                        base_url='http://127.0.0.1:1/v1', marker='synthetic'))
    try:
        runtime.activate(ProviderRevision('revision', target['endpoint'], 'external', 'model', 10, 'synthetic'))
        first = identity()
        second = {**identity('input-b', 'child-b'), 'native_id': 'second'}
        runtime.prepare_input(first); runtime.prepare_input(second)
        assert len(patches) == 3
        assert [c.initialize_model for c, _ in patches] == [False, True, True]
        expected = {'keyFile': str(key), 'grantsFile': str(publisher.grants_file)}
        assert all(row['config'] == expected for _, row in patches)
        assert all(Path(row['name']).samefile('apps/aiops_dsh_runtime/web_access/index.mjs')
                   for _, row in patches)
    finally:
        runtime.close()
        for peer in peers: peer.close()
        rig.finish()
    # Bridge cleanup affects only its requests, never the shared publication.
    assert publisher.grants_file.exists() and key.exists()
    disabled = NativeHistoryBridge(tmp_path/'disabled')
    assert 'aiops-web-access' not in disabled.prepare().read_text()
    disabled.close()


def test_probe_excludes_web_access_even_when_parent_configured(tmp_path, monkeypatch):
    import test_dsh_probe_diagnostics as probe
    access = HostWebAccess(tmp_path/'key', tmp_path/'grants')
    monkeypatch.setattr(probe, 'NativeModelRuntime', partial(NativeModelRuntime, web_access=access))
    runtime, revision, observed = probe.probe_runtime(tmp_path, 'success')
    try:
        # The existing probe external SDK accepts only config: any access injection fails.
        assert runtime.probe(revision, 'local-only').ok
        assert observed.submits == 1
    finally:
        runtime.close()
