"""Pure dispatch/controlled Adapter tests. No listener, child or real network."""
import asyncio
import json
from dataclasses import replace
import pytest

from aiops.contracts.observability_source import canonical_json,digest,parse
from aiops.contracts.observability_transport import encode_source_transport,decode_source_transport
from apps.observability_http import dispatch
from apps.observability_source import SourceRouteResolution
from apps.observability_network import NetworkError
from apps.mcp_prometheus.facade import query_metrics
from test_observability_source_transport_contract import scene,route,CALLER,PEER


def test_v2_dispatch_unexpected_query_exception_is_closed_without_io():
    c=scene();calls=[]
    async def resolver(**kw):
        calls.append('lookup')
        return SourceRouteResolution(route(c),canonical_json(c['key']),digest(c['request']),canonical_json(c['context']),CALLER,10000000)
    async def exchange(*_):raise AssertionError('no backend exchange for unexpected query exception')
    async def broken(*a,**kw):calls.append('query');raise RuntimeError('private backend detail')
    payload=decode_source_transport(encode_source_transport(record_key=c['key'],expected_request=c['request'],
        context=c['context'],remaining_microseconds=12000000))
    raw=asyncio.run(dispatch(payload,tool_name='query_metrics',query_path='/query_metrics',query_handler=broken,
        source_resolver=resolver,caller_identity=CALLER,inbound_peer=PEER,request_started=100,exchange=exchange,clock=lambda:100))
    value=parse(raw)
    assert value['status']=='failed' and calls==['lookup','query'] and 'read_result' not in value
    assert 'private' not in raw.decode()


@pytest.mark.parametrize('missing',['resolver','identity','peer','exchange','clock'])
def test_source_dispatch_missing_assembly_never_calls_query(missing):
    c=scene();calls=[]
    async def query(*a,**kw):calls.append(kw);raise AssertionError('closed')
    async def resolver(**kw):raise AssertionError('must not lookup without assembly')
    async def exchange(*_):raise AssertionError('must not exchange')
    options=dict(source_resolver=resolver,caller_identity=CALLER,inbound_peer=PEER,request_started=100,exchange=exchange,clock=lambda:100)
    options[dict(resolver='source_resolver',identity='caller_identity',peer='inbound_peer',exchange='exchange',clock='clock')[missing]]=None
    payload=decode_source_transport(encode_source_transport(record_key=c['key'],expected_request=c['request'],context=c['context'],remaining_microseconds=12000000))
    raw=asyncio.run(dispatch(payload,tool_name='query_metrics',query_path='/query_metrics',query_handler=query,**options))
    assert parse(raw)['status']=='failed' and calls==[]


def diagnostic_events(caplog):
    return [json.loads(record.getMessage()) for record in caplog.records
            if record.name == 'apps.observability_http']


async def diagnostic_dispatch(request_id, *, exchange, query=query_metrics, bad_route=False,
                              caller=CALLER, peer=PEER):
    c = scene()
    c['request']['request_id'] = c['key']['request_id'] = request_id
    async def resolver(**kw):
        selected = route(c)
        if bad_route:
            selected = replace(selected, origin='http://backend.test')
        return SourceRouteResolution(selected, canonical_json(c['key']), digest(c['request']),
                                     canonical_json(c['context']), CALLER, 10000000)
    payload = decode_source_transport(encode_source_transport(record_key=c['key'],
        expected_request=c['request'], context=c['context'], remaining_microseconds=12000000))
    return await dispatch(payload, tool_name='query_metrics', query_path='/query_metrics',
        query_handler=query, source_resolver=resolver, caller_identity=caller, inbound_peer=peer,
        request_started=100, exchange=exchange, clock=lambda:100)


def test_diagnostic_network_first_failure_survives_seal_and_drops_secrets(caplog):
    seen = []
    async def exchange(*_):
        exc = NetworkError('invalid_framing')
        exc.diagnostic_code, exc.diagnostic_http_status = 'transfer_encoding_present', 503
        exc.private = 'SECRET_URL_TOKEN_BODY'
        raise exc
    async def query(args, *, source):
        try:
            return await query_metrics(args, source=source)
        finally:
            seen.append(source.first_failure)
    wire = asyncio.run(diagnostic_dispatch('network-failure', exchange=exchange, query=query))
    event, = diagnostic_events(caplog)
    assert parse(wire)['errors'][0]['code'] == 'execution_failed'
    assert parse(wire)['errors'][0]['message'] == 'source_response_withheld'
    assert event['request_id'] == 'network-failure'
    assert event['primary']['stage'] == 'source_execute'
    assert event['primary']['error_class'] == 'transport_rejected'
    assert event['primary']['code'] == 'transfer_encoding_present'
    assert event['primary']['http_status'] == 503
    assert event['secondary']['code'] == 'execution_unproven'
    assert seen == [event['primary']]
    # The retained first failure is JSON values, not an exception/traceback/locals.
    saved = json.dumps(seen, allow_nan=False)
    assert 'SECRET' not in saved + caplog.text + wire.decode()
    assert event['primary']['frames'] and len(event['primary']['frames']) <= 4
    assert all(frame['file'].startswith(('apps/', 'aiops/contracts/')) and
               type(frame['line']) is int for frame in event['primary']['frames'])
    assert 'test_observability' not in json.dumps(event)


@pytest.mark.parametrize('kind', ['envelope', 'limit'])
def test_diagnostic_seal_internal_rejections_are_observable(caplog, kind):
    from apps.observability_source import BackendResponse
    async def exchange(request, budget):
        c = scene()
        return BackendResponse(request, b'{"status":"success","data":{"resultType":"matrix","result":[]}}',
            c['profile'].backend_peer, c['profile'].source_generation,
            c['profile'].backend_identity_digest, c['profile'].tenant)
    async def query(args, *, source):
        envelope = await query_metrics(args, source=source)
        return {'private': 'SECRET_PAYLOAD'} if kind == 'envelope' else replace(envelope, summary='x'*70000)
    wire = asyncio.run(diagnostic_dispatch('seal-'+kind, exchange=exchange, query=query))
    event, = diagnostic_events(caplog)
    assert parse(wire)['status'] == 'failed' and 'read_result' not in parse(wire)
    assert event['primary']['stage'] == ('seal_envelope' if kind == 'envelope' else 'seal_limit')
    assert event['primary']['code'] == ('invalid_envelope' if kind == 'envelope' else 'final_wire_limit')
    assert event['primary']['http_status'] == 200
    assert 'secondary' not in event and 'SECRET' not in caplog.text + wire.decode()


def test_diagnostic_constructor_failure_has_controlled_location(caplog):
    async def forbidden(*_):
        raise AssertionError('backend must not send')
    wire = asyncio.run(diagnostic_dispatch('construct-failure', exchange=forbidden, bad_route=True))
    event, = diagnostic_events(caplog)
    assert parse(wire)['errors'][0]['message'] == 'execution_failed'
    assert event['primary']['stage'] == 'source_input'
    assert event['primary']['code'] == 'route_mismatch'
    assert any(frame['file'] == 'apps/observability_source.py' for frame in event['primary']['frames'])


@pytest.mark.parametrize('kind', ['lookup', 'payload'])
def test_diagnostic_real_runtime_source_handler_emits_actual_event(caplog, kind):
    from test_mcp_observability_runtime import invoke, mcp_scene, observed

    from aiops.contracts.observability_records import MEDIA_TYPE as LOOKUP_TYPE
    f = mcp_scene()
    original = f.scene.outbound
    def outbound(client, kw):
        if client.origin == ('https://gateway.test' if kind == 'lookup' else 'https://backend.test'):
            return observed(client, kw, b'{"private":"SECRET_BACKEND"}',
                            media=LOOKUP_TYPE if kind == 'lookup' else 'application/json')
        return original(client, kw)
    f.scene.outbound = outbound
    try:
        status, raw, _ = invoke(f.runtime.handler, body=f.body, peer=f.c['profile'].gateway_peer,
                                token_value=f.incoming)
        event, = diagnostic_events(caplog)
        assert status == 200 and parse(raw)['status'] == 'failed'
        assert event['request_id'] == f.c['request']['request_id']
        assert event['primary']['code'] == ('invalid_schema' if kind == 'lookup' else 'backend_schema_invalid')
        assert event['primary']['stage'] == ('source_input' if kind == 'lookup' else 'query')
        expected_file = ('apps/observability_record_resolver.py' if kind == 'lookup'
                         else 'apps/mcp_prometheus/facade.py')
        assert any(frame['file'] == expected_file for frame in event['primary']['frames'])
        assert event['primary']['http_status'] == (None if kind == 'lookup' else 200)
        assert 'SECRET' not in caplog.text + raw.decode()
        assert len([origin for origin, _ in f.scene.calls if origin == 'https://backend.test']) == (kind == 'payload')
    finally:
        f.runtime.close()


def test_diagnostic_concurrent_calls_and_hostile_error_metadata_do_not_mix(caplog):
    class SECRET_DYNAMIC_EXCEPTION(RuntimeError):
        pass
    async def broken(*_):
        await asyncio.sleep(0)
        raise SECRET_DYNAMIC_EXCEPTION('SECRET_URL_BODY')
    async def malformed(*_):
        await asyncio.sleep(0)
        exc = NetworkError('invalid_framing')
        exc.diagnostic_code, exc.diagnostic_http_status = 'SECRET_CODE', True
        raise exc
    async def both():
        return await asyncio.gather(diagnostic_dispatch('request-one', exchange=broken),
                                    diagnostic_dispatch('request-two', exchange=malformed))
    wires = asyncio.run(both())
    events = {event['request_id']: event for event in diagnostic_events(caplog)}
    assert len(events) == 2 and all(parse(wire)['status'] == 'failed' for wire in wires)
    assert events['request-one']['primary']['error_class'] == 'other'
    assert events['request-one']['primary']['code'] == 'unclassified'
    assert events['request-two']['primary']['error_class'] == 'transport_rejected'
    assert events['request-two']['primary']['code'] == 'invalid_framing'
    assert events['request-two']['primary']['http_status'] is None
    assert 'SECRET' not in caplog.text


@pytest.mark.parametrize('denial', ['id', 'identity', 'peer'])
def test_diagnostic_request_identity_and_id_are_checked_before_log(caplog, denial):
    async def fail(*_):
        raise RuntimeError('SECRET')
    wire = asyncio.run(diagnostic_dispatch('SECRET/bad' if denial == 'id' else 'identity-check',
        exchange=fail, caller='untrusted' if denial == 'identity' else CALLER,
        peer=replace(PEER, authenticated=False) if denial == 'peer' else PEER))
    assert parse(wire)['status'] == 'failed' and not diagnostic_events(caplog)


def test_diagnostic_broken_sink_does_not_change_business_response(monkeypatch):
    from apps import observability_http
    async def fail(*_):
        raise TimeoutError('SECRET_TIMEOUT')
    baseline = asyncio.run(diagnostic_dispatch('sink-test', exchange=fail))
    calls = []
    def broken(*args, **kw):
        calls.append(True)
        raise OSError('SECRET_SINK')
    monkeypatch.setattr(observability_http.logger, 'warning', broken)
    assert asyncio.run(diagnostic_dispatch('sink-test', exchange=fail)) == baseline
    assert calls == [True]
