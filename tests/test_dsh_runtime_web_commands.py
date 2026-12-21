"""Runtime contracts through admission, signed TLS HTTP and resident execution ownership."""
import http.client
import json
import ssl
import threading

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.contracts.dsh import canonical_json
from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.http import RuntimeHTTPServer
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeClient
from test_dsh_input_delivery import admission_case, admission_input
from test_dsh_runtime_service import Adapter
from test_dsh_runtime_http import signed
from test_dsh_runtime_https_native import certificates
from test_dsh_native_execution import execution, identity


class WebAdapter(Adapter):
    def __init__(self):
        super().__init__()
        self.cancels, self.requests = [], []
    def dispatch(self, native_id, content, *, action, execution_deadline=None, request_id=None):
        self.requests.append(request_id)
        super().dispatch(native_id, content, action=action, execution_deadline=execution_deadline)
        self.projection.update(client_request_id=request_id, message_id='native-message', turn_end_seq=-1)
        return 'native-message'
    def cancel(self, native_id, *, runtime_epoch, turn):
        self.cancels.append((native_id, runtime_epoch, turn))
        return {'cancelled': False, 'reason': 'stale'} if turn != self.projection.get('turn_start_seq') else {'cancelled': True}


def test_admission_request_identity_receipt_view_and_separate_cancel(tmp_path):
    adapter = WebAdapter()
    service, _, deliveries, _ = admission_case(tmp_path, adapter=adapter)
    value = {**admission_input(service), 'client_request_id': 'original-request'}
    try:
        status, receipt = service.submit('native-1', value)
        assert status == 202 and receipt['message_id'] == 'native-message'
        assert service.submit('native-1', value) == (200, receipt) and adapter.requests == ['original-request']
        view = service.view('native-1')
        assert view['client_request_id'] == 'original-request' and view['message_id'] == 'native-message'
        before = deliveries.lookup_operation(value['operation_id'])
        turn = view['turn_start_seq']
        assert service.cancel('native-1', {'cancelId': 'C', 'runtime_epoch': 'old', 'turn': turn}) == {'cancelled': False, 'reason': 'stale'}
        assert adapter.cancels == []
        assert service.cancel('native-1', {'cancelId': 'C', 'runtime_epoch': service.runtime_epoch, 'turn': turn}) == {'cancelled': True}
        assert deliveries.lookup_operation(value['operation_id']) == before and adapter.requests == ['original-request']
    finally:
        adapter.released.set()
        service.close()


def test_signed_cancel_tls_rejects_tamper_replay_wrong_role_and_maps_old_epoch_without_retry(tmp_path):
    adapter = WebAdapter()
    service, _, _, _ = admission_case(tmp_path, adapter=adapter)
    key = Ed25519PrivateKey.generate()
    cert, private = certificates(tmp_path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, private)
    verifier = RequestVerifier({'gateway': key.public_key(), 'callback': key.public_key()},
        permitted_roles={'gateway', 'dsh_tool_callback'}, roles={'gateway': 'gateway', 'callback': 'dsh_tool_callback'})
    server = RuntimeHTTPServer(('0.0.0.0', 0), service, verifier, tls_context=tls)
    worker = threading.Thread(target=server.serve_forever, name='m0c3b-test-runtime', daemon=True)
    worker.start()
    client = DshRuntimeClient(f'https://localhost:{server.server_port}', 'gateway', key, ca_file=str(cert))
    path = '/internal/v1/sessions/native-1/cancel'
    value = {'cancelId': 'C', 'runtime_epoch': service.runtime_epoch, 'turn': 1}
    body = canonical_json(value)
    def post(headers, raw=body):
        connection = http.client.HTTPSConnection('localhost', server.server_port, context=ssl.create_default_context(cafile=str(cert)), timeout=3)
        try:
            connection.request('POST', path, raw, {**headers, 'Content-Type': 'application/json'})
            response = connection.getresponse()
            return response.status, json.load(response)
        finally:
            connection.close()
    try:
        assert post({})[0] == 401
        headers = signed(key, 'POST', path, body, epoch=service.runtime_epoch)
        assert post(headers, body + b' ')[0] == 401
        callback = signed(key, 'POST', path, body, epoch=service.runtime_epoch)
        callback['X-AIOps-Key-Id'] = 'callback'
        assert post(callback)[0] == 403 and adapter.cancels == []
        assert post(headers)[0] == 200
        assert post(headers)[1]['error']['code'] == 'nonce_replayed'
        assert len(adapter.cancels) == 1
        assert client.cancel('native-1', {**value, 'runtime_epoch': 'old'}) == {'cancelled': False, 'reason': 'stale'}
        assert len(adapter.cancels) == 1 and not adapter.dispatched
    finally:
        server.shutdown(); server.server_close(); worker.join(3); service.close()


def test_resident_execution_request_and_cancel_use_only_existing_input_child():
    with execution() as (owner, events, sdks, transports):
        assert owner.cancel('cold', runtime_epoch='epoch', turn=1) == {'cancelled': False, 'reason': 'idle'}
        assert sdks == []
        from types import SimpleNamespace
        owner.activate(SimpleNamespace(revision='revision', image_input_supported=True), 'targets',
            lambda transport, identity, proxy: 'input-config', lambda: 'history-config')
        assert owner.cancel('native', runtime_epoch='epoch', turn=1) == {'cancelled': False, 'reason': 'idle'}
        assert len(sdks) == 1 and not transports
        owner.prepare_input(identity())
        assert owner.dispatch('native', 'question', action='start', request_id='request') == 'ack'
        assert next(e for e in events if isinstance(e, tuple) and e[0] == 'prompt')[4]['request_id'] == 'request'
        cancels = []
        sdks[-1].cancel = lambda native_id, **kwargs: cancels.append((native_id, kwargs)) or {'cancelled': True}
        assert owner.cancel('native', runtime_epoch='epoch', turn=2) == {'cancelled': True}
        assert cancels == [('native', {'runtime_epoch': 'epoch', 'turn': 2})]
        assert len(sdks) == 2 and len(transports) == 1


def test_model_assembly_uses_input_identity_epoch_for_child_config_and_cancel(tmp_path):
    from test_dsh_runtime_model_owner_lifecycle import Rig, REVISION
    rig = Rig(tmp_path)
    runtime = rig.runtime
    target = {**identity(), 'model_revision': REVISION.revision, 'runtime_epoch': 'trusted-input-epoch'}
    try:
        runtime.activate(REVISION)
        runtime.prepare_input(target)
        child = rig.sdks[-1]
        assert child.config.runtime_epoch == 'trusted-input-epoch'
        assert rig.sdks[0].config.initialize_model is False
        calls = []
        child.cancel = lambda native_id, **kwargs: calls.append((native_id, kwargs)) or {'cancelled': True}
        assert runtime.cancel('native', runtime_epoch='trusted-input-epoch', turn=3) == {'cancelled': True}
        assert calls == [('native', {'runtime_epoch': 'trusted-input-epoch', 'turn': 3})]
    finally:
        runtime.close()


def test_native_view_reports_rpc_identity_from_durable_pending_claimed_and_user_records(tmp_path):
    from test_dsh_runtime_change_planning_projection import HistoryHost
    host = HistoryHost(tmp_path / 'host')
    message = {'id': 'durable-message', 'role': 'user', 'source': {'kind': 'user', 'rpcId': 'web-request'},
        'content': [{'type': 'text', 'text': json.dumps({'aiops_input_v1': True, 'operation_id': 'operation',
            'model_revision': 'revision-1', 'runtime_epoch': 'epoch', 'profile_digest': 'a' * 64, 'capacity_class': 'interactive'})}]}
    stages = [
        [{'type': 'agent/inbox/spliced', 'data': {'target': 'next-turn', 'start': 0, 'inserted': [message]}}],
        [{'type': 'turn/start', 'data': {'turn': 1}},
         {'type': 'agent/inbox/spliced', 'data': {'target': 'next-turn', 'start': 0, 'removedCount': 1, 'inserted': []}}],
        [{'type': 'user/message', 'data': message}],
    ]
    events = []
    try:
        for stage in stages:
            events.extend(stage)
            host.set_events('native', [{**event, 'seq': n, 'time': 0} for n, event in enumerate(events)])
            view = host.query('native')
            assert view['client_request_id'] == 'web-request' and view['message_id'] == 'durable-message'
            assert view['input_operation_id'] == 'operation' and view['input_seq'] >= 0
    finally:
        host.close()


def test_epoch_change_after_validation_cannot_retarget_a_frozen_cancel():
    from apps.aiops_dsh_runtime.service import RuntimeService
    class EpochChanges(RuntimeService):
        # Controlled runtime epoch source: the first observation is the frozen
        # epoch; a completed configuration change publishes another afterward.
        @property
        def runtime_epoch(self):
            current, self.epoch = self.epoch, 'new-epoch'
            return current
    from types import SimpleNamespace
    calls = []
    service = object.__new__(EpochChanges)
    service.epoch = 'frozen-epoch'
    service.adapter = SimpleNamespace(cancel=lambda native_id, **target:
        calls.append(target) or {'cancelled': False, 'reason': 'stale'})
    assert service.cancel('native', {'cancelId': 'C', 'runtime_epoch': 'frozen-epoch', 'turn': 10}) == {'cancelled': False, 'reason': 'stale'}
    assert calls == [{'runtime_epoch': 'frozen-epoch', 'turn': 10}]
