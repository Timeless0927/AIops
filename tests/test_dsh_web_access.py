"""Current Gateway identities and native read authority, without a network/model."""
import json
import secrets
import subprocess
from types import SimpleNamespace

import pytest

from apps.aiops_k8s_gateway.dsh_web_access import DshWebAccess, WebAccessDenied
from apps.aiops_dsh_runtime.web_access.grants import WebGrants
from test_gateway_session_status import identity
from dsh_gateway_fixtures import gateway_state
from test_gateway_dsh_chat import module, start
from test_gateway_dsh_messages import core as message_core, message, upload


def test_gateway_cookie_origin_native_shapes_and_cross_language_binding(identity, tmp_path):
    session = identity.sessions.issue(identity.actor)
    native = [{'id':'private-chat','title':'Synthetic'}]
    grants = []
    access = DshWebAccess(identity=identity.adapter,sessions=identity.sessions,database=identity.database,
        clock=lambda:identity.now[0],nonce=lambda:secrets.token_urlsafe(24),key=b'k'*32,origin='http://localhost:8080',
        readable_native=lambda session,chat_id,*,runtime_epoch:{'native_id':'own-native'},chats_for=lambda s:native,
        runtime_epoch=lambda:'epoch',publish_grant=lambda grant,*,runtime_epoch:grants.append(grant))
    def request(path='/dsh/api/session/page', **extra):
        return SimpleNamespace(command='POST',path=path,headers={'Cookie':'aiops_session='+session.token,
            'Origin':'http://localhost:8080',**extra})
    body = json.dumps({'method':'session/page','payload':{'args':{'request':{
        'address':{'kind':'session','sessionId':'own-native'}}}}}).encode()
    actor, path, grant = access.authorize(request(),body)
    assert actor.actor.actor_id == identity.actor.actor_id
    combo='/dsh/plugins/??@deepseek-ai/dsh-client-modules/client.js,other/client.js&rev=a%2Fb&token=forged'
    get=request(combo);get.command='GET'
    assert access.authorize(get,b'')[1]==combo.removesuffix('&token=forged')
    for changed in [body.replace(b'own-native',b'other-native'), body.replace(b'"session"',b'"child"'), b'{}']:
        with pytest.raises(WebAccessDenied):access.authorize(request(),changed)
    for headers in [{'Origin':'http://elsewhere'},{'Sec-Fetch-Site':'cross-site'},{'Cookie':'dsh-auth=forged'}]:
        with pytest.raises(WebAccessDenied):access.authorize(request(**headers),body)
    for method in ['session/prompt','session/cancel','settings/set','workspace/list','session/uploadFileBinary']:
        with pytest.raises(WebAccessDenied):access.authorize(request('/dsh/api/'+method),body)
    wire=access.headers(actor,grant,'POST','/api/session/page',body)
    fixture=tmp_path/'principal.json'
    fixture.write_text(json.dumps({'key':'k'*32,'headers':wire,'body':body.decode(),
        'time':identity.now[0],'grant':grant}))
    completed=subprocess.run(['node','tests/dsh_web_admission_contract.mjs',str(fixture)],capture_output=True,text=True,timeout=10)
    assert completed.returncode==0,completed.stdout+completed.stderr
    identity.sessions.revoke(session.token)
    assert access.refresh(actor)['sessions']==[]
    identity.now[0]=actor.expires_at+1
    expired=access.refresh(actor)
    assert expired['sessions']==[] and expired['validUntil']>identity.now[0]


@pytest.mark.parametrize('change',['other-owner','session','user','role','binding'])
def test_readable_native_reuses_current_history_authority(tmp_path,change):
    state=gateway_state(tmp_path)
    service,chats,runtime=module(state)
    session=state.session();chat=chats.create(session.actor.actor_id,idempotency_key='private')
    service.submit_input(session,chat['id'],start(state.target_id),request_id='seed')
    assert service.readable_native(session,chat['id'],request_id='before')['native_id']
    if change=='other-owner':session=state.session('bob')
    elif change=='session':state.sessions.revoke(session.token)
    elif change=='user':
        state.identities.mutate(collection='users',target_id=session.actor.actor_id,payload={'active':False},
            actor_id='setup',reason='test disable',action='users_update',request_id='disable')
    else:
        with state.database.connect() as conn:
            if change=='role':conn.execute('UPDATE role_bindings SET active=0 WHERE id=?',(state.role_id,))
            else:conn.execute("UPDATE dsh_chat_links SET binding_fingerprint=? WHERE chat_id=?",('f'*64,chat['id']))
    with pytest.raises(ValueError):service.readable_native(session,chat['id'],request_id='after')


@pytest.mark.parametrize('change',['not-ready','expired','image-failed'])
def test_readable_native_checks_retained_attachments_and_delivery(tmp_path,change):
    state=gateway_state(tmp_path)
    service,chats,attachments,runtime=message_core(state)
    session=state.session('bob');chat=chats.create(session.actor.actor_id,idempotency_key='private')
    file=upload(attachments,session.actor.actor_id,chat['id'])
    service.submit_input(session,chat['id'],message(attachments=[file['id']]),request_id='seed')
    assert service.readable_native(session,chat['id'],request_id='before')['native_id']
    with state.database.connect() as conn:
        if change=='not-ready':conn.execute("UPDATE chat_attachments SET status='failed' WHERE id=?",(file['id'],))
        elif change=='expired':
            conn.execute('UPDATE chat_sessions SET expires_at=? WHERE id=?',(state.now[0]+1,chat['id']))
            state.now[0]+=2
        else:conn.execute("UPDATE dsh_chat_inputs SET image_delivery_state='failed' WHERE chat_id=?",(chat['id'],))
    with pytest.raises(ValueError):service.readable_native(session,chat['id'],request_id='after')


def test_runtime_grant_bridge_refuses_expired_stale_and_duplicate_native_ids():
    published=[];bridge=WebGrants(clock=lambda:100,publish=published.append)
    grant={'actor':'alice','rev':2,'validUntil':110,'sessions':[{'nativeId':'own','title':'Synthetic','withheld':[]}]}
    assert bridge.update(grant)=={'accepted':True}
    for bad in [{**grant,'rev':1},{**grant,'validUntil':100},{**grant,'validUntil':116},
                {**grant,'sessions':grant['sessions']*2}]:
        with pytest.raises(ValueError):bridge.update(bad)
    assert len(published)==1


def test_readable_native_projects_only_associated_withheld_delivery(tmp_path):
    state=gateway_state(tmp_path)
    service,chats,attachments,_=message_core(state)
    session=state.session('bob');chat=chats.create(session.actor.actor_id,idempotency_key='withheld')
    file=upload(attachments,session.actor.actor_id,chat['id'])
    service.submit_input(session,chat['id'],message(attachments=[file['id']]),request_id='seed')
    with state.database.connect() as conn:
        conn.execute("UPDATE dsh_chat_inputs SET image_delivery_state='failed',image_delivery_seq=42 WHERE chat_id=?",(chat['id'],))
    assert service.readable_native(session,chat['id'],request_id='withheld')['withheld']==[42]
    with state.database.connect() as conn:
        conn.execute("UPDATE chat_attachments SET status='failed' WHERE id=?",(file['id'],))
    with pytest.raises(ValueError):service.readable_native(session,chat['id'],request_id='revoked')


def test_runtime_requires_service_auth_for_grants_and_explicit_principal_forwarding():
    import http.client
    from test_dsh_web_transport import mounted
    from test_dsh_runtime_http import signed
    with mounted() as (runtime,key,calls,_):
        published=[]
        runtime.web_grants=WebGrants(clock=lambda:100,publish=published.append)
        path='/internal/v1/dsh-web/grants'
        body=json.dumps({'actor':'alice','rev':1,'validUntil':110,'sessions':[]}).encode()
        def send(method,path,body,headers):
            connection=http.client.HTTPConnection('127.0.0.1',runtime.server_port,timeout=3)
            try:
                connection.request(method,path,body,headers=headers)
                response=connection.getresponse();response.read();return response.status
            finally:connection.close()
        assert send('POST',path,body,{'Content-Type':'application/json'})==401
        assert not published
        assert send('POST',path,body,{**signed(key,'POST',path,body),'Content-Type':'application/json'})==200
        assert published[0]['actor']=='alice'
        path='/dsh/'
        assert send('GET',path,b'',signed(key,'GET',path))==401
        assert not calls
        principal={'X-AIOps-Principal':'signed-user','X-AIOps-Principal-Sig':'signed-proof','X-AIOps-Body-Sha256':'a'*64}
        assert send('GET',path,b'',{**signed(key,'GET',path),**principal})==200
        assert calls[0][1]['X-AIOps-Principal']=='signed-user'
