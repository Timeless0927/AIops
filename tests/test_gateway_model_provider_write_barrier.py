"""No-listener signed management, real identity and durable rejected audit."""
import io
import json
from email.message import Message
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.domain.identity import Actor
from aiops.model_provider_client import ModelProviderClient
from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.http import RuntimeHandler
from apps.aiops_k8s_gateway import model_provider_http as gateway
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.gateway_sessions import GatewaySessions
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.identity_http import IdentityHTTPAdapter
from test_dsh_model_configuration_write_barrier import Rig, FIELDS, caught


class Request:
    def __init__(self, method, payload=None, *, token=None, csrf=None, request_id='gateway-write'):
        self.command, self.payload, self.request_id = method, payload, request_id
        self.headers, self.responses = Message(), []
        if token:
            self.headers['Cookie'] = 'aiops_session='+token
        if csrf:
            self.headers['X-CSRF-Token'] = csrf

    def read_json_body(self):
        return dict(self.payload)

    def write_json(self, status, body):
        self.responses.append((int(status), body))


def error(code, message, request_id):
    return dict(error=dict(code=code,message=message),request_id=request_id)


class SignedBytes:
    """Only the byte carrier is replaced; parser, signature and routing stay real."""
    def __init__(self, rig, key):
        self.server = SimpleNamespace(service=rig.service, model_provider=rig.http,
            verifier=RequestVerifier({'gateway':key.public_key()}, permitted_roles={'gateway'},
                                     clock=lambda:1700000000))
        self.requests = []

    def open(self, request, timeout):
        path = urlsplit(request.full_url).path
        method, body = request.get_method(), request.data or b''
        headers = dict(request.header_items())
        headers.update({'Host':'runtime.owned','Content-Length':str(len(body))})
        wire = (method+' '+path+' HTTP/1.1\r\n'+''.join(k+': '+v+'\r\n' for k,v in headers.items())+'\r\n').encode()+body
        handler = RuntimeHandler.__new__(RuntimeHandler)
        handler.server, handler.rfile, handler.wfile = self.server, io.BytesIO(wire), io.BytesIO()
        handler.client_address = ('owned',0)
        RuntimeHandler.handle_one_request(handler)
        output = handler.wfile.getvalue()
        head, divider, content = output.partition(b'\r\n\r\n')
        assert divider and head.startswith(b'HTTP/1.1 ')
        self.requests.append((method,path,headers,content))
        response = io.BytesIO(content)
        response.status = int(head.split()[1])
        return response


class GatewayRig:
    def __init__(self, root, monkeypatch):
        self.runtime = Rig(root/'runtime')
        self.now = [1700000000.0]
        clock = lambda:self.now[0]
        self.database = GatewayDatabase(root/'gateway.db')
        self.audit = GatewayAudit(self.database, clock=clock)
        identities = IdentityAdministration(self.database, clock=clock, id_factory=lambda prefix:prefix+'-owned')
        _, user = identities.mutate(collection='users', target_id=None,
            payload=dict(username='admin',display_name='Owned admin',password='owned-fixture-password'),
            actor_id='fixture', reason='fixture', action='fixture_user', request_id='fixture-user')
        identities.ensure_platform_administrator(user['id'])
        self.actor = Actor(user['id'],'admin','Owned admin',auth_source='local')
        self.sessions = GatewaySessions(self.database, clock=clock,
            token_factory=lambda:'owned-session-token', active_actor_lookup=lambda username:self.actor)
        self.session = self.sessions.issue(self.actor)
        self.identity = IdentityHTTPAdapter(self.sessions, identities, self.audit,
            login=lambda *_:self.actor, request_id_for=lambda h:h.request_id, error_payload=error)
        csrf = Request('GET',token=self.session.token)
        assert self.identity.dispatch(csrf,'/auth/csrf')
        self.csrf = csrf.responses[0][1]['csrf_token']
        key = Ed25519PrivateKey.from_private_bytes(b'k'*32)
        self.wire = SignedBytes(self.runtime,key)
        self.client = ModelProviderClient('https://runtime.owned','gateway',key,
            clock=lambda:1700000000,opener=self.wire)
        monkeypatch.setattr(gateway.ModelProviderClient,'from_config',lambda **_:self.client)
        self.http = gateway.ModelProviderHTTPAdapter(self.audit.record, self.identity.authorize_admin,
            self.identity.require_fresh_auth, self.identity.request_session, lambda h:h.request_id,error)

    def request(self, method, *, token=True, csrf=True, request_id='gateway-write'):
        fields = dict(expected_revision=self.runtime.revision,reason='controlled write attempt')
        if method == 'PUT':
            fields.update(FIELDS,model='changed')
        result = Request(method,fields,token=self.session.token if token else None,
            csrf=self.csrf if csrf else None,request_id=request_id)
        assert self.http.dispatch(result,'/api/v1/admin/model-provider')
        return result.responses[0]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    result = GatewayRig(tmp_path,monkeypatch)
    try:
        yield result
    finally:
        result.runtime.finish()


@pytest.mark.parametrize('method',['PUT','DELETE'])
def test_barrier_rejection_keeps_provider_and_commits_masked_rejected_audit(rig, method):
    failure = OSError('external cleanup fault')
    rig.runtime.cleanup_error = failure
    before = rig.runtime.snapshot()
    # Establish the real acquired-resource debt before going through signed HTTP.
    assert rig.runtime.request(method)[0] == 503
    assert rig.runtime.snapshot() == before
    previous = rig.audit.recent()
    status, body = rig.request(method)
    assert status in (409,503) and body['error']['code'] in ('runtime_busy','owner_unavailable')
    assert rig.runtime.snapshot() == before
    rows = rig.audit.recent()
    assert all(row in rows for row in previous) and len(rows) == len(previous)+1
    row = next(item for item in rows if item['request_id']=='gateway-write')
    assert row['actor_id'] == rig.actor.actor_id and row['reason']=='controlled write attempt'
    assert row['action'] == ('model_provider_update' if method=='PUT' else 'model_provider_delete')
    assert row['result']=='rejected' and row['before'] is None and row['after'] is None
    assert FIELDS['api_key'] not in json.dumps(rows)+json.dumps(body)
    signed = [r for r in rig.wire.requests if r[0] == method]
    assert len(signed)==1 and any(k.lower()=='x-aiops-signature' for k in signed[0][2])
    assert caught(rig.runtime.service.close) is failure
    assert caught(rig.runtime.service.close) is failure
    assert rig.runtime.runs==0


@pytest.mark.parametrize('denial',['unauthorized','csrf_required','fresh_auth_required'])
def test_auth_csrf_and_fresh_denial_never_enters_configuration_window(rig, denial):
    if denial=='fresh_auth_required':
        rig.now[0] += 301
    before, counts, previous = rig.runtime.snapshot(), rig.runtime.counts(), rig.audit.recent()
    status, body = rig.request('PUT',token=denial!='unauthorized',csrf=denial!='csrf_required')
    assert status == (401 if denial=='unauthorized' else 403)
    assert body['error']['code']==denial
    assert rig.runtime.snapshot()==before and rig.runtime.counts()==counts and not rig.wire.requests
    rows = rig.audit.recent()
    assert len(rows)==len(previous)+1 and any(row['result']==denial for row in rows)


def test_invalid_service_signature_is_rejected_before_management(rig):
    # A different real signer sends a request with a valid current epoch.
    wrong = Ed25519PrivateKey.from_private_bytes(b'w'*32)
    client = ModelProviderClient('https://runtime.owned','gateway',wrong,
        clock=lambda:1700000000,opener=rig.wire)
    before, counts = rig.runtime.snapshot(), rig.runtime.counts()
    status, body = client.call('PUT','/internal/v1/model-provider',dict(FIELDS,
        actor_id='admin',operation_id='wrong-key',expected_revision=rig.runtime.revision))
    assert status==401 and body['error']['code']=='unauthorized'
    assert rig.runtime.snapshot()==before and rig.runtime.counts()==counts
