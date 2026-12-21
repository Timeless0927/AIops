"""Runtime assembly through controlled HTTPS/file/listener seams only."""
import asyncio
import base64
import copy
import hashlib
from dataclasses import asdict, replace
from email.message import Message
import io
import http.client
import json
import socket
import ssl
from types import SimpleNamespace

import pytest

from aiops.contracts.observability_records import PATH, MEDIA_TYPE as LOOKUP_TYPE, record_bytes, record_digest
from aiops.contracts.observability_source import canonical_json, parse
from aiops.contracts.observability_transport import MEDIA_TYPE, encode_source_transport
from apps import observability_runtime as runtime
from apps.observability_network import HTTPSClient, HTTPSResponse, TLSPeer
from apps.observability_source import BackendRequest
from test_observability_network import ControlledSocket, CERTIFICATE, chunked, response
from test_observability_network import scene as network_scene  # noqa: F401
from apps.mcp_prometheus.facade import query_metrics
from observability_read_fixtures import v2_scene, owner_rows


def token(identity, *, exp=2000000000, suffix='one'):
    payload = base64.urlsafe_b64encode(json.dumps(dict(sub=identity, exp=exp)).encode()).decode().rstrip('=')
    return 'eyJhbGciOiJSUzI1NiJ9.'+payload+'.'+suffix


def connection(origin, peer):
    return dict(origin=origin, address=['192.0.2.7', 443], capacity=2,
        tls=dict(ca_file='/approved/ca', cert_file='/approved/cert', key_file='/approved/key'),
        peer=dict(identity=peer, certificate_sha256='a'*64))


def common_config(kind, records, identity, inbound):
    return dict(version=1, kind=kind, namespace='offline', identity=identity,
        token_path='/projected/internal', token_review=dict(token_path='/projected/kube',
            connection=connection('https://kube.test', 'kube-peer')),
        record_profiles=[asdict(p) for p in records], listener=dict(address=['0.0.0.0', 8444], capacity=2,
            tls=dict(ca_file='/approved/ca', cert_file='/approved/cert', key_file='/approved/key'),
            peers=[dict(identity=p, certificate_sha256=f'{i+1:064x}') for i,p in enumerate(inbound)]))


def mcp_config(records):
    p = records[0]
    value = common_config(p.capability, records, p.mcp_identity, sorted({r.gateway_peer for r in records}))
    value['lookup'] = dict(profile=dict(endpoint='https://gateway.test'+PATH,
        profile_id=p.profile_id, revision=p.revision, gateway_peer='gateway-control-peer',
        mcp_identity=p.mcp_identity, audience=p.audience),
        connection=connection('https://gateway.test', 'gateway-control-peer'))
    value['backends'] = [dict(connection=connection(p.origin,p.backend_peer),
        source_generation=p.source_generation, backend_identity_digest=p.backend_identity_digest, tenant=p.tenant)]
    return value


class IOScene:
    def __init__(self):
        self.ticks, self.wall = 100., 1793578501
        self.clients, self.listeners, self.calls, self.reads, self.tls = [], [], [], [], []
        self.tokens, self.identities = {}, {}
        self.review_change = lambda status:status
        self.hook, self.outbound = lambda client, kw:None, None
        self.listener_failure = False

    def register(self, identity, path=None, *, exp=2000000000, suffix='one'):
        value = token(identity, exp=exp, suffix=suffix)
        self.identities[value] = identity
        if path:
            self.tokens[path] = value
        return value

    def seams(self):
        scene = self

        def tls_loader(value, *, server=False):
            scene.tls.append((value, server))
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
            context.verify_mode = ssl.CERT_REQUIRED
            return context

        def token_loader(path):
            scene.reads.append(path)
            return {'Authorization':'Bearer '+scene.tokens.get(path, 'controlled-kube-token')}

        class Client:
            def __init__(self, **kw):
                self.origin, self.peer, self.closed = kw['origin'], kw['peer'], False
                self.options = kw
                scene.clients.append(self)

            def request(self, **kw):
                assert not self.closed
                runtime.remaining(lambda:scene.ticks, kw['deadline'])
                scene.calls.append((self.origin, copy.deepcopy(kw)))
                scene.hook(self,kw)
                if self.origin == 'https://kube.test':
                    value = json.loads(kw['body'])
                    assert value['spec']['audiences'] == ['aiops-internal']
                    status = dict(authenticated=True, audiences=['aiops-internal'],
                        user=dict(username=scene.identities.get(value['spec']['token'], 'unknown')))
                    body = canonical_json(dict(apiVersion='authentication.k8s.io/v1', kind='TokenReview',
                                               status=scene.review_change(status)))
                    out = observed(self, kw, body)
                else:
                    assert scene.outbound is not None
                    out = scene.outbound(self,kw)
                runtime.remaining(lambda:scene.ticks, kw['deadline'])
                return out

            def close(self):
                self.closed = True

        class Listener:
            def __init__(self, handler, **kw):
                self.handler, self.options = handler, kw
                self.started, self.closed = False, False
                scene.listeners.append(self)

            def start(self):
                assert not self.started and not self.closed
                if scene.listener_failure:
                    raise OSError('controlled start failure')
                self.started = True

            def close(self, *, timeout=12):
                assert 0 < timeout <= 12
                self.closed = True

        return dict(clock=lambda:scene.ticks, wall_clock=lambda:scene.wall, tls_loader=tls_loader,
                    token_loader=token_loader, client_factory=Client, listener_factory=Listener)


def observed(client, kw, body, *, media='application/json', status=200):
    return HTTPSResponse(body, status, (('content-type',media),('content-length',str(len(body)))),
        kw['method'],kw['url'],kw['headers'],kw['body'],client.peer.identity,kw['headers'])


def invoke(handler_type, *, body, peer, token_value, path='/query_metrics', media=MEDIA_TYPE,
           deadline=112., headers=()):
    handler = object.__new__(handler_type)
    handler.command, handler.path = 'POST', path
    handler.request_version, handler.requestline = 'HTTP/1.1', 'POST '+path+' HTTP/1.1'
    handler.network_peer, handler.network_deadline = peer, deadline
    handler.headers = Message()
    for k,v in (('Authorization','Bearer '+token_value),('Content-Type',media),
                ('Content-Length',str(len(body))))+headers:
        handler.headers[k] = v
    handler.rfile,handler.wfile = io.BytesIO(body),io.BytesIO()
    handler.do_POST()
    head,raw = handler.wfile.getvalue().split(b'\r\n\r\n',1)
    status = int(head.split(b' ',2)[1])
    output_headers = tuple(tuple(line.decode().split(': ',1)) for line in head.split(b'\r\n')[1:])
    return status, raw, output_headers


def mcp_scene():
    c = v2_scene()
    scene = IOScene()
    p = c['profile']
    incoming = scene.register(p.gateway_identity)
    scene.register(p.mcp_identity,'/projected/internal')
    def outbound(client, kw):
        if client.origin == 'https://gateway.test':
            value = json.loads(kw['body'])
            raw = record_bytes(dict(version=2, lookup_request_digest=record_digest(value),
                lookup_id=value['lookup_id'], record_digest=record_digest(c['record']), record=c['record'],
                valid_for_microseconds=10000000))
            return observed(client,kw,raw,media=LOOKUP_TYPE)
        rows = [dict(metric=r['metric'],values=[r['last_value']]) for r in owner_rows()]
        return observed(client,kw,canonical_json(dict(status='success',data=dict(resultType='matrix',result=rows))))
    scene.outbound = outbound
    assembled = runtime.MCPObservabilityRuntime(mcp_config([p]), service_name='metrics',tool_name='query_metrics',
        query_handler=query_metrics, lookup_id=lambda:'lookup', **scene.seams())
    body = encode_source_transport(record_key=c['key'],expected_request=c['request'],context=c['context'],
                                   remaining_microseconds=12000000)
    return SimpleNamespace(c=c,scene=scene,runtime=assembled,body=body,incoming=incoming)


def test_disabled_configuration_never_reads_files_or_constructs_io():
    def forbidden(*a,**kw):
        raise AssertionError('disabled runtime must not touch I/O')
    assert runtime.MCPObservabilityRuntime.from_environ({},config_reader=forbidden,
        service_name='metrics',tool_name='query_metrics',query_handler=query_metrics,
        client_factory=forbidden,tls_loader=forbidden) is None
    with pytest.raises(ValueError):
        runtime.MCPObservabilityRuntime.from_environ({runtime.CONFIG_ENV:'relative'},config_reader=forbidden)


def test_source_handler_uses_real_resolver_review_backend_and_seal():
    f = mcp_scene()
    try:
        assert not f.scene.listeners[0].started and not f.scene.calls and not f.scene.reads
        f.runtime.start()
        status,raw,_ = invoke(f.runtime.handler,body=f.body,peer=f.c['profile'].gateway_peer,token_value=f.incoming)
        value = parse(raw)
        assert status == 200 and value['status'] == 'succeeded' and value['read_result']['record_key']==f.c['key']
        assert [origin for origin,kw in f.scene.calls] == ['https://kube.test','https://kube.test',
                                                        'https://gateway.test','https://backend.test']
        assert all(100 < kw['deadline'] <= 112 for origin,kw in f.scene.calls)
        assert all(kw.get('allow_chunked_response', False) is (origin == 'https://backend.test')
                   for origin,kw in f.scene.calls)
        assert f.scene.reads == ['/projected/kube','/projected/internal','/projected/kube']
    finally:
        f.runtime.close()
    assert all(c.closed for c in f.scene.clients) and f.scene.listeners[0].closed


@pytest.mark.parametrize('case', ['valid', 'utf8', 'schema', 'status', 'truncated'])
def test_source_handler_real_chunked_parser_seals_only_complete_business_result(request, monkeypatch, case):
    scene = request.getfixturevalue('network_scene')
    # asyncio uses its ordinary local self-pipe; only the connection seam below
    # supplies a controlled socket. No real connect, bind, DNS or TLS is used.
    monkeypatch.setattr(socket, 'socket', socket.SocketType)

    class Connection(http.client.HTTPConnection):
        def __init__(self, *, host, port, **kw):
            super().__init__(host, port)
        def connect(self):
            self.sock = ControlledSocket(scene)
            self.sock.handshaken = True
            scene.sockets.append(self.sock)
        def abort(self):
            if self.sock is not None:
                self.sock.close()
            self.close()

    f = mcp_scene()
    backend = HTTPSClient(origin='https://backend.test', address=('192.0.2.7', 443),
        tls_context=scene.client.context, peer=TLSPeer(f.c['profile'].backend_peer, hashlib.sha256(CERTIFICATE).hexdigest()),
        clock=scene.clock, connection_factory=Connection)
    rows = [{'metric': r['metric'], 'values': [r['last_value']]} for r in owner_rows()]
    body = canonical_json({'status': 'success', 'data': {'resultType': 'matrix', 'result': rows}})
    if case == 'utf8':
        body = b'\xff'
    elif case == 'schema':
        body = b'{"status":"error"}'
    encoded = chunked(body)
    scene.raw = response(encoded[:-2] if case == 'truncated' else encoded,
        status=503 if case == 'status' else 200, headers=[('Transfer-Encoding', 'ChUnKeD \t')])
    scene.chunk, scene.now = 1, f.scene.ticks
    f.runtime.backends[0][0].request = backend.request
    try:
        _, raw, _ = invoke(f.runtime.handler, body=f.body, peer=f.c['profile'].gateway_peer, token_value=f.incoming)
        value = parse(raw)
        assert value['status'] == ('succeeded' if case == 'valid' else 'failed')
        assert ('read_result' in value) is (case == 'valid')
        assert all(not kw.get('allow_chunked_response', False) for _, kw in f.scene.calls)
    finally:
        backend.close()
        f.runtime.close()
    assert len(scene.sockets) == 1 and scene.sockets[0].closed


@pytest.mark.parametrize('failure', ['peer','wrong_sa','audience','unauthenticated','review_late','expired_local',
                                   'duplicate_auth','ordinary_json'])
def test_source_runtime_denial_has_zero_lookup_and_backend(failure):
    f = mcp_scene()
    peer,extra,media,body = f.c['profile'].gateway_peer,(),MEDIA_TYPE,f.body
    if failure == 'peer':
        peer = 'unapproved'
    elif failure == 'wrong_sa':
        f.scene.review_change = lambda s:dict(s,user=dict(username='system:serviceaccount:offline:runtime'))
    elif failure == 'audience':
        f.scene.review_change = lambda s:dict(s,audiences=['other'])
    elif failure == 'unauthenticated':
        f.scene.review_change = lambda s:dict(s,authenticated=False)
    elif failure == 'review_late':
        f.scene.hook = lambda c,kw:setattr(f.scene,'ticks',112.)
    elif failure == 'expired_local':
        f.scene.register(f.c['profile'].mcp_identity,'/projected/internal',exp=int(f.scene.wall)+1)
    elif failure == 'duplicate_auth':
        extra = (('Authorization','Bearer duplicate'),)
    else:
        body,media = b'{}','application/json'
    try:
        status,raw,_ = invoke(f.runtime.handler,body=body,peer=peer,token_value=f.incoming,headers=extra,media=media)
        assert 'read_result' not in parse(raw)
        assert not any(origin != 'https://kube.test' for origin,kw in f.scene.calls)
    finally:
        f.runtime.close()


def test_listener_deadline_caps_review_lookup_and_backend_without_changing_wire():
    f = mcp_scene()
    try:
        status,raw,_ = invoke(f.runtime.handler,body=f.body,peer=f.c['profile'].gateway_peer,
                             token_value=f.incoming,deadline=105.)
        assert status==200 and parse(raw)['status']=='succeeded'
        assert all(kw['deadline']<=105 for origin,kw in f.scene.calls)
        lookup = next(kw for origin,kw in f.scene.calls if origin=='https://gateway.test')
        assert 0 < json.loads(lookup['body'])['remaining_microseconds'] <= 5000000
    finally:
        f.runtime.close()


@pytest.mark.parametrize('target,origin', [
    ('lookup_exchange', 'https://gateway.test'),
    ('backend_exchange', 'https://backend.test'),
])
@pytest.mark.parametrize('delay', [1., 5.])
def test_exchange_scheduling_consumes_original_listener_budget(monkeypatch, target, origin, delay):
    f = mcp_scene()
    original = asyncio.wait_for
    delayed = []

    async def schedule(awaitable, timeout):
        if awaitable.cr_code.co_name == target:
            f.scene.ticks += delay
            delayed.append(True)
        return await original(awaitable, timeout)

    monkeypatch.setattr(asyncio, 'wait_for', schedule)
    try:
        status, raw, _ = invoke(f.runtime.handler, body=f.body, peer=f.c['profile'].gateway_peer,
                               token_value=f.incoming, deadline=105.)
        calls = [kw for actual, kw in f.scene.calls if actual == origin]
        assert delayed == [True]
        assert all(kw['deadline'] <= 105. for _, kw in f.scene.calls)
        if delay < 5.:
            assert status == 200 and parse(raw)['status'] == 'succeeded'
            assert len(calls) == 1 and calls[0]['deadline'] == 105.
        else:
            assert calls == [] and status == 503
    finally:
        f.runtime.close()


@pytest.mark.parametrize('target,origin', [
    ('lookup_exchange', 'https://gateway.test'),
    ('backend_exchange', 'https://backend.test'),
])
def test_exchange_pending_calls_keep_independent_deadlines(target, origin):
    f = mcp_scene()
    p = f.runtime.profile

    def pending(budget):
        if target == 'lookup_exchange':
            body = record_bytes(dict(version=2, record_key=f.c['key'], expected_digest='a'*64,
                                     lookup_id='isolated', remaining_microseconds=12000000))
            return f.runtime.lookup_exchange(method='POST', url=p.endpoint, headers=(), body=body,
                profile=p, response_limit=524288, remaining_seconds=budget)
        return f.runtime.backend_exchange(BackendRequest('GET', 'https://backend.test/read', ()), budget)

    async def run():
        first, second = pending(5), pending(10)
        f.scene.ticks = 101.
        await asyncio.gather(second, first)

    try:
        asyncio.run(run())
        assert [kw['deadline'] for actual, kw in f.scene.calls if actual == origin] == [110., 105.]
    finally:
        f.runtime.close()


def test_rotation_and_actual_exchange_metadata_are_preserved():
    f = mcp_scene()
    try:
        p = f.runtime.profile
        first = f.runtime.lookup_authentication(profile=p,deadline=112)
        changed = f.scene.register(p.mcp_identity,'/projected/internal',suffix='rotated')
        second = f.runtime.lookup_authentication(profile=p,deadline=112)
        assert first.headers != second.headers and second.headers == (('authorization','Bearer '+changed),)
        original = f.scene.outbound
        def altered(c,kw):
            return replace(original(c,kw),method='GET',url=c.origin+'/actual',request_headers=(('accept','actual'),),
                           body=b'actual',peer='observed-other-peer')
        f.scene.outbound = altered
        lookup = record_bytes(dict(version=2,record_key=f.c['key'],expected_digest='a'*64,lookup_id='mapping',
                                   remaining_microseconds=12000000))
        response = asyncio.run(f.runtime.lookup_exchange(method='POST',url=p.endpoint,headers=(),body=lookup,
            profile=p,response_limit=524288,remaining_seconds=12))
        assert (response.actual_method,response.actual_url,response.actual_headers,response.actual_body,response.peer)==(
            'GET','https://gateway.test/actual',(('accept','actual'),),b'actual','observed-other-peer')
        req = BackendRequest('GET','https://backend.test/read',(('accept','application/json'),))
        backend = asyncio.run(f.runtime.backend_exchange(req,12))
        assert backend.request == BackendRequest('GET','https://backend.test/actual',(('accept','actual'),),b'actual')
        assert backend.peer == 'observed-other-peer'
    finally:
        f.runtime.close()


def test_explicit_invalid_profile_and_start_failure_close_owned_io():
    c = v2_scene()
    config = mcp_config([c['profile']])
    config['lookup']['profile']['gateway_peer'] = 'wrong'
    scene = IOScene()
    with pytest.raises(ValueError):
        runtime.MCPObservabilityRuntime(config, service_name='metrics',tool_name='query_metrics',
                                        query_handler=query_metrics,**scene.seams())
    assert scene.clients and all(client.closed for client in scene.clients)
    f = mcp_scene()
    f.scene.listener_failure = True
    with pytest.raises(OSError):
        f.runtime.start()
    assert all(c.closed for c in f.scene.clients) and f.scene.listeners[0].closed


def test_main_wrapper_preserves_ordinary_facade_when_disabled(monkeypatch):
    from apps import observability_http
    calls = []
    monkeypatch.delenv(runtime.CONFIG_ENV,raising=False)
    monkeypatch.setattr(observability_http,'run_service',lambda **kw:calls.append(kw))
    runtime.run_service(service_name='metrics',tool_name='query_metrics',query_handler=query_metrics)
    assert calls==[dict(service_name='metrics',tool_name='query_metrics',query_handler=query_metrics)]


def test_main_wrapper_enabled_owns_start_and_close_on_ordinary_failure(monkeypatch):
    from apps import observability_http
    f=mcp_scene()
    monkeypatch.setattr(runtime.MCPObservabilityRuntime,'from_environ',lambda *a,**kw:f.runtime)
    def ordinary(**kw):
        assert f.scene.listeners[0].started
        raise RuntimeError('controlled ordinary server exit')
    monkeypatch.setattr(observability_http,'run_service',ordinary)
    with pytest.raises(RuntimeError,match='controlled ordinary server exit'):
        runtime.run_service(service_name='metrics',tool_name='query_metrics',query_handler=query_metrics)
    assert all(c.closed for c in f.scene.clients) and f.scene.listeners[0].closed


def test_close_fences_authentication_and_exchange_before_credentials_or_io():
    f=mcp_scene()
    f.runtime.close()
    reads,calls=len(f.scene.reads),len(f.scene.calls)
    with pytest.raises(ValueError,match='runtime_closed'):
        f.runtime.lookup_authentication(profile=f.runtime.profile,deadline=112)
    with pytest.raises(ValueError,match='runtime_closed'):
        asyncio.run(f.runtime.backend_exchange(BackendRequest('GET','https://backend.test/read',()),12))
    assert (len(f.scene.reads),len(f.scene.calls))==(reads,calls)
