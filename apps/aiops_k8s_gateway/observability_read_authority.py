"""Request-scoped phase authority on a caller-owned Gateway transaction.

This owner retains no external integrity proof and never commits. Integration,
principal/grant and delivery gates remain with their existing domain owners.
"""
from __future__ import annotations

import hashlib
import math
from . import observability_read_actor_schema  # noqa: F401 - register owned forward migration
from aiops.contracts.observability_records import (
    RecordProfile, key_fields, lookup_value, record_bytes, record_value, record_digest,
    validate_record, validate_ownership,
)
from aiops.contracts.observability_source import fields, require, digest, instant, parse, validate_request


class ObservabilityReadFailure(ValueError):
    """Validated MCP rejection codes only; never an accepted read or source proof."""

    def __init__(self, codes: tuple[str, ...]):
        super().__init__('MCP read failed')
        self.codes = codes


def _failed_result(envelope, request):
    fields(envelope, 'request_id tool_name status summary correlation_id data evidence_refs '
                    'audit truncated next_cursor errors')
    require(envelope['request_id'] == request['request_id'] and
            envelope['tool_name'] == request['capability'] and
            envelope['correlation_id'] in (None, request['request_id']), 'response_mismatch')
    require(type(envelope['summary']) is str and type(envelope['data']) is dict and
            type(envelope['audit']) is dict and type(envelope['truncated']) is bool and
            (envelope['next_cursor'] is None or type(envelope['next_cursor']) is str) and
            type(envelope['evidence_refs']) is list and
            type(envelope['errors']) is list and bool(envelope['errors']))
    for ref in envelope['evidence_refs']:
        fields(ref, 'ref_id source cluster_id namespace service time_range query_digest cursor')
        require(all(type(ref[k]) is str for k in ('ref_id', 'source', 'cluster_id')) and
                all(ref[k] is None or type(ref[k]) is str for k in
                    ('namespace', 'service', 'time_range', 'query_digest', 'cursor')))
    codes = []
    for error in envelope['errors']:
        fields(error, 'code message details')
        require(type(error['code']) is str and error['code'] in (
            'invalid_request', 'query_rejected', 'timeout', 'backend_unavailable',
            'execution_failed', 'query_cost_exceeded') and
            type(error['message']) is str and type(error['details']) is dict)
        codes.append(error['code'])
    if 'error_code' in envelope['audit']:
        code = envelope['audit']['error_code']
        require(type(code) is str and all(code == item for item in codes))
    raise ObservabilityReadFailure(tuple(codes))


def _key(key):
    key_fields(key)
    return tuple(key[k] for k in ('authenticated_gateway','gateway_startup_id','request_id','phase'))


def read_result(raw, *, key, request):
    """Verify the actual authenticated MCP exchange's final envelope bytes."""
    require(type(raw) is bytes and 0 < len(raw) <= 65536, 'response_too_large')
    envelope = parse(raw)
    from aiops.contracts.observability_source import canonical_json
    require(canonical_json(envelope) == raw, 'noncanonical_response')
    require(type(envelope) is dict)
    if envelope.get('status') == 'failed':
        _failed_result(envelope, request)
    result = fields(envelope.pop('read_result'), 'version record_key expected_digest payload_digest')
    require(type(result['version']) is int and result['version'] == 2 and
            result['record_key'] == key and result['expected_digest'] == digest(request) and
            result['payload_digest'] == digest(envelope), 'read_result_mismatch')
    require(envelope.get('request_id') == request['request_id'] and
            envelope.get('tool_name') == request['capability'] and
            envelope.get('status') in ('succeeded','partial'), 'response_mismatch')
    return envelope


class ObservabilityReadAuthority:
    def __init__(self, *, gateway_identity, startup_id, audience, record_profiles=()):
        from aiops.contracts.observability_source import text
        for v in (gateway_identity,startup_id,audience): text(v)
        self.gateway_identity, self.startup_id, self.audience = gateway_identity,startup_id,audience
        self.record_profiles = tuple(record_profiles)

    def key(self, request_id, phase):
        return key_fields(dict(authenticated_gateway=self.gateway_identity,gateway_startup_id=self.startup_id,
                               request_id=request_id,phase=phase))

    def profile(self, binding):
        candidates = [p for p in self.record_profiles if type(p) is RecordProfile and
                      p.integration_id == binding['integration_id'] and p.capability == binding['capability']]
        require(len(candidates) == 1, 'record_profile_unavailable')
        p = candidates[0]; p.data()
        require(p.gateway_identity == self.gateway_identity and p.audience == self.audience,
                'record_profile_changed')
        return p

    def _transaction(self, conn):
        require(conn.in_transaction, 'read_transaction_required')

    def _call(self, conn, call_id, request_id):
        row = conn.execute('SELECT c.*,g.expires_at AS grant_expires_at,a.actor_id,g.tool_session_id '
            'FROM tool_calls c JOIN tool_grants g ON g.id=c.tool_grant_id '
            'JOIN tool_sessions s ON s.id=g.tool_session_id '
            'JOIN tool_grant_authorizations a ON a.grant_id=g.id WHERE c.id=?',(call_id,)).fetchone()
        require(row is not None and row['state'] == 'admitted' and row['request_id'] == request_id,
                'call_mismatch')
        return row

    def ownership_in(self, conn, *, call_id):
        self._transaction(conn)
        row = conn.execute('SELECT * FROM observability_read_ownership WHERE call_id=?',(call_id,)).fetchone()
        require(row is not None, 'ownership_missing')
        own = validate_ownership(record_value(bytes(row['canonical'])))
        require(own['digest'] == row['digest'] and own['request_digest'] == digest(parse(bytes(row['request'])))
                and own['response_digest'] == hashlib.sha256(bytes(row['response'])).hexdigest(), 'ownership_corrupt')
        return own

    def record_phase_in(self, conn, *, record, local_deadline, monotonic_now):
        self._transaction(conn)
        record = validate_record(record_value(record_bytes(record)))
        key = record['record_key']; now = record['b_authorization']['authorized_at']
        require(key == self.key(key['request_id'],key['phase']), 'startup_mismatch')
        require(record['record_profile'] == self.profile(record['binding']).data(), 'record_profile_changed')
        require(all(type(v) in (int,float) and math.isfinite(v) for v in (local_deadline,monotonic_now))
                and monotonic_now < local_deadline <= monotonic_now+12, 'budget_exhausted')
        call = self._call(conn,record['call_id'],key['request_id']); spec = record['read_scope']['spec']
        require(call['arguments_sha256'] == spec['arguments_digest'] and call['tool_revision'] == spec['tool_revision']
                and call['actor_id'] == record['b_authorization']['actor'], 'call_mismatch')
        from .tool_facts import ToolFacts
        require(ToolFacts.anchor_in(conn,call['tool_session_id']) == record['read_scope']['anchor'], 'anchor_changed')
        from datetime import datetime, timezone
        require(instant(now) < instant(record['expires_at']) <= instant(datetime.fromtimestamp(
            call['grant_expires_at'],timezone.utc).isoformat()), 'record_expired')
        audit = conn.execute('SELECT * FROM admin_audit WHERE id=?',(record['b_authorization']['audit_ref'],)).fetchone()
        require(audit is not None and audit['request_id'] == key['request_id'] and audit['actor_id'] == call['actor_id']
                and audit['action'] == 'mcp_integration_invoke_authorized' and audit['result'] == 'success' and
                parse(audit['after_json']) == dict(phase=key['phase'],
                    expected_executed_request_digest=digest(record['expected_request'])), 'audit_mismatch')
        if key['phase'] == 'main':
            require(self.ownership_in(conn,call_id=record['call_id']) == record['ownership'], 'ownership_mismatch')
        raw = record_bytes(record); h = record_digest(record)
        # A second INSERT cannot renew a phase, even with identical material.
        conn.execute('INSERT INTO observability_read_phase_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            (*_key(key),record['call_id'],record['call_id'] if key['phase']=='main' else None,h,raw,
             local_deadline,monotonic_now,record['expires_at'],record['b_authorization']['audit_ref']))
        return h

    def read_phase_in(self, conn, *, key, requester, profile, now, monotonic_now):
        self._transaction(conn)
        require(key == self.key(key['request_id'],key['phase']), 'startup_mismatch')
        row = conn.execute('SELECT * FROM observability_read_phase_records WHERE authenticated_gateway=? '
            'AND startup_id=? AND request_id=? AND phase=?',_key(key)).fetchone()
        require(row is not None, 'record_missing')
        record = validate_record(record_value(bytes(row['canonical'])))
        require(record_digest(record) == row['digest'] and record['record_key'] == key, 'record_corrupt')
        p = self.profile(record['binding'])
        require(type(profile) is RecordProfile and p == profile and record['record_profile'] == p.data(),
                'record_profile_changed')
        require(requester == dict(identity=p.mcp_identity,peer=p.mcp_peer,profile_id=p.mcp_peer_profile_id,
                                  profile_revision=p.mcp_peer_profile_revision), 'requester_forbidden')
        require(type(monotonic_now) in (int,float) and math.isfinite(monotonic_now) and
                row['recorded_monotonic'] <= monotonic_now < row['local_deadline'] and
                instant(record['b_authorization']['authorized_at']) <= instant(now) < instant(record['expires_at']),
                'record_expired')
        self._call(conn,record['call_id'],key['request_id'])
        if key['phase'] == 'main':
            require(record['ownership'] == self.ownership_in(conn,call_id=record['call_id']), 'ownership_changed')
        return record,row['local_deadline']

    def claim_phase_in(self, conn, *, record, lookup, requester, now):
        self._transaction(conn)
        lookup = lookup_value(record_bytes(lookup,limit=16384))
        record = validate_record(record_value(record_bytes(record)))
        row = conn.execute('SELECT canonical FROM observability_read_phase_records WHERE authenticated_gateway=? '
            'AND startup_id=? AND request_id=? AND phase=?',_key(record['record_key'])).fetchone()
        require(row is not None and bytes(row[0]) == record_bytes(record), 'record_changed')
        require(instant(record['b_authorization']['authorized_at']) <= instant(now) < instant(record['expires_at']),
                'record_expired')
        self._call(conn,record['call_id'],record['record_key']['request_id'])
        require(lookup['record_key'] == record['record_key'] and
                lookup['expected_digest'] == digest(record['expected_request']), 'lookup_mismatch')
        # One atomic INSERT decides the claim; no preclaim occupancy check, UPDATE or retry.
        conn.execute('INSERT INTO observability_read_phase_lookups VALUES (?,?,?,?,?,?,?,?,?)',
            (*_key(record['record_key']),requester,lookup['lookup_id'],record_digest(lookup),record_digest(record),now))
        return record_digest(record)

    def _accepted_phase(self, conn, *, call_id, request, response, now, monotonic_now):
        key = self.key(request['request_id'],request['phase'])
        row = conn.execute('SELECT canonical FROM observability_read_phase_records WHERE authenticated_gateway=? '
            'AND startup_id=? AND request_id=? AND phase=?',_key(key)).fetchone()
        require(row is not None, 'phase_missing')
        record = validate_record(record_value(bytes(row[0]))); p = self.profile(record['binding'])
        actual,_ = self.read_phase_in(conn,key=key,requester=dict(identity=p.mcp_identity,peer=p.mcp_peer,
            profile_id=p.mcp_peer_profile_id,profile_revision=p.mcp_peer_profile_revision),profile=p,
            now=now,monotonic_now=monotonic_now)
        claim = conn.execute('SELECT outcome_digest FROM observability_read_phase_lookups WHERE '
            'authenticated_gateway=? AND startup_id=? AND request_id=? AND phase=?',_key(key)).fetchone()
        require(actual['call_id'] == call_id and actual['expected_request'] == request and
                claim is not None and claim[0] == record_digest(actual), 'phase_claim_mismatch')
        read_result(response,key=key,request=request)
        return actual

    def retain_ownership_in(self, conn, *, call_id, request, response, ownership, now, monotonic_now):
        self._transaction(conn)
        require(request['phase'] == 'ownership', 'phase_mismatch')
        self._accepted_phase(conn,call_id=call_id,request=request,response=response,now=now,monotonic_now=monotonic_now)
        own = dict(request_digest=digest(request),response_digest=hashlib.sha256(response).hexdigest(),
                   pods=sorted(ownership.pods),reused=sorted(ownership.reused),gaps=sorted(ownership.gaps))
        own['digest'] = record_digest(own); validate_ownership(own)
        conn.execute('INSERT INTO observability_read_ownership VALUES (?,?,?,?,?,?,?)',
            (call_id,request['request_id'],record_bytes(request,limit=65536),response,record_bytes(own),own['digest'],now))
        return own

    def validate_accept_in(self, conn, *, call_id, requests, responses, ownership, now, monotonic_now):
        self._transaction(conn)
        require(set(requests) == set(responses) and set(requests) in ({'ownership'},{'ownership','main'}))
        own = self.ownership_in(conn,call_id=call_id)
        require(own == ownership and (bool(own['pods']) == ('main' in requests)), 'ownership_changed')
        row = conn.execute('SELECT request,response FROM observability_read_ownership WHERE call_id=?',(call_id,)).fetchone()
        require(bytes(row[0]) == record_bytes(requests['ownership']) and bytes(row[1]) == responses['ownership'])
        for phase,request in requests.items():
            validate_request(request); require(request['phase'] == phase)
            self._accepted_phase(conn,call_id=call_id,request=request,response=responses[phase],
                                 now=now,monotonic_now=monotonic_now)
        return digest(dict(call_id=call_id,requests=requests,
                           responses={k:hashlib.sha256(v).hexdigest() for k,v in responses.items()},ownership=own))
