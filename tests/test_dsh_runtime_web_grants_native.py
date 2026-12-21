"""One offline native assembly contract; no prompt, model or browser."""
import hashlib
import hmac
import base64
import http.client
import json
import os
from pathlib import Path
import time
import uuid

from aiops.contracts.dsh_model_provider import ProviderRevision
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig
from apps.aiops_dsh_runtime.web_access.grants import AtomicGrantPublisher, HostWebAccess, WebGrants
from test_dsh_native_execution import identity
from test_dsh_runtime_web_routes_native import prepare_test_home


def test_real_history_and_two_input_hosts_admit_latest_shared_grant(tmp_path):
    home = tmp_path/'home'
    prepare_test_home(home)
    publisher = AtomicGrantPublisher(tmp_path/'runtime/native-history/web-access')
    key = publisher.grants_file.parent/'key'
    key.write_bytes(b'synthetic-m2b1-key-32-bytes-long!!'); key.chmod(0o600)
    access = HostWebAccess(key, publisher.grants_file)
    grants = WebGrants(clock=time.time, publish=publisher)
    native = NativeRoot.acquire(home)
    target = {'endpoint': 'https://fixture.example.test/v1', 'endpoint_scope': 'external',
              'protocol': 'openai-completions'}
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=home, workspace=tmp_path/'work',
        runtime_dir=tmp_path/'runtime', profile='aiops-web', shutdown_timeout_seconds=10,
        extra_patches=(Path('apps/aiops_dsh_runtime/readonly.patch.yml').resolve(),)),
        ApprovedModelTargets([target]), native_root=native, web_access=access)
    hosts, observations = [], []
    def publish(rev):
        grants.update({'actor': 'alice', 'rev': rev, 'validUntil': time.time()+15, 'sessions': []})
    def get(route, rev):
        endpoint = route.endpoint
        hosts.append(endpoint)
        value = {'actor': 'alice', 'gsid': 'synthetic-login', 'grantsRev': rev,
                 'exp': time.time()+30, 'nonce': uuid.uuid4().hex}
        encoded = base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')
        digest = hashlib.sha256(b'').hexdigest()
        signature = base64.urlsafe_b64encode(hmac.digest(key.read_bytes(),
            '\n'.join(['GET', '/', encoded, digest]).encode(), 'sha256')).decode().rstrip('=')
        connection = http.client.HTTPConnection(endpoint.origin.removeprefix('http://'), timeout=3)
        try:
            connection.request('GET', '/', headers={'Host': 'dsh-host.internal',
                'X-AIOps-Principal': encoded, 'X-AIOps-Principal-Sig': signature,
                'X-AIOps-Body-Sha256': digest})
            response = connection.getresponse(); response.read()
            observations.append({'scope': route.native_id, 'pid': endpoint.pid, 'origin': endpoint.origin,
                                 'rev': rev, 'status': response.status})
            return response.status
        finally:
            connection.close()
    try:
        runtime.activate(ProviderRevision('revision', target['endpoint'], 'external', 'model', 10, 'synthetic'))
        publish(1)
        first = identity(); second = {**identity('input-b', 'child-b'), 'native_id': 'second'}
        runtime.prepare_input(first)
        publish(2)
        runtime.prepare_input(second)
        publish(3)
        for sid in (None, 'native', 'second'):
            route = runtime.web_route(runtime_epoch='epoch', native_id=sid)
            assert get(route, 3) == 200
        assert len({endpoint.pid for endpoint in hosts}) == 3
    finally:
        runtime.close()
        closed = native.close()
        (tmp_path/'grant-evidence.json').write_text(json.dumps({'hosts': observations,
            'root_closed': closed, 'model_calls': 0, 'prompts': 0,
            'keyFile': str(key), 'grantsFile': str(publisher.grants_file)}, indent=2))
    assert closed
    for endpoint in hosts:
        try:
            os.kill(endpoint.pid, 0)
        except ProcessLookupError:
            continue
        raise AssertionError('Owned Host is still alive')
