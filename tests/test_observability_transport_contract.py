"""Pure V2 wire decoding; structure never supplies authority."""
import copy
import json
import pytest
from aiops.contracts.observability_source import canonical_json,digest,validate_request
from aiops.contracts.observability_transport import MAX_WIRE,decode_source_transport,encode_source_transport
from observability_read_fixtures import v2_scene


def dump(value):return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()


def test_source_transport_v2_exact_lossless_and_v1_rejected():
    c=v2_scene()
    raw=encode_source_transport(record_key=c['key'],expected_request=c['request'],context=c['context'],remaining_microseconds=12000000)
    value=decode_source_transport(raw)
    assert value.record_key==c['key'] and value.expected_request==c['request'] and value.context==c['context']
    assert json.loads(raw)['source_transport_version']==2
    base=json.loads(raw);bad=[]
    for k,v in [('source_transport_version',1),('source_transport_version',True),('remaining_microseconds',0),
        ('remaining_microseconds',True),('remaining_microseconds',12000001),('remaining_microseconds',1.0)]:
        changed=copy.deepcopy(base);changed[k]=v;bad.append(dump(changed))
    for k in base:
        changed=copy.deepcopy(base);del changed[k];bad.append(dump(changed))
    for path in ((),('record_key',),('context',),('context','target'),('context','target','identity'),
                 ('expected_request',),('expected_request','backend_request'),('expected_request','projection')):
        changed=copy.deepcopy(base);node=changed
        for k in path:node=node[k]
        node['unknown']=True;bad.append(dump(changed))
    for old in ('permit_b64','permit_encoding','permit_id'):
        changed=copy.deepcopy(base);changed[old]='legacy';bad.append(dump(changed))
    bad += [raw+b' ',b' '+raw,b'\xff',b'{}',raw.replace(b'{',b'{"x":1,"x":2,',1),
            b'['*17+b'0'+b']'*17,b' '*(MAX_WIRE+1),raw.replace(b'12000000',b'99999999999999999')]
    for malformed in bad:
        with pytest.raises(ValueError):decode_source_transport(malformed)


@pytest.mark.parametrize('change',['query','start','end','step','limit','method','path','tenant'])
def test_executed_request_exact_backend_cross_binding(change):
    c=v2_scene();r=c['request'];b=r['backend_request']
    if change=='query':b['query_parameters']['query']+=' other'
    elif change in ('start','end','step'):b['query_parameters'][change]='0'
    elif change=='limit':r['limit']=1
    elif change=='method':b['method']='POST'
    elif change=='path':b['path']='/other'
    else:r['tenant']='another'
    with pytest.raises(ValueError):validate_request(r)
