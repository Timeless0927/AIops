"""Registry-owned current Integration/route gate and request phase invocation."""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timezone
from aiops.contracts.observability_records import record_digest, lookup_value, record_bytes, RecordProfile
from aiops.contracts.observability_source import Invalid, canonical_json, digest, instant, validate_request, require
from .mcp_capabilities import MCPRegistryError
from .mcp_read_transport import CredentialReference, FrozenReadRoute, PreparedRead
from .observability_read_authority import ObservabilityReadAuthority, ObservabilityReadFailure, read_result


def _credential(row):
    return CredentialReference(row['id'],None if row['credential_nonce'] is None else bytes(row['credential_nonce']),
        None if row['credential_ciphertext'] is None else bytes(row['credential_ciphertext']),
        row['credential_sha256'],row['credential_key_fingerprint'])


class _RegistryReads:
    def invoke_read_phase(self, binding, expected_request, *, target, actor_id, request_id,
                          context_digest, deadline, call_id, read_scope, source_check=None,
                          prepare_send=None, authorize_send_in=None):
        owner = self._read_authority
        if (type(owner) is not ObservabilityReadAuthority or self._read_transport is None or
                not callable(prepare_send) or not callable(authorize_send_in) or
                type(deadline) not in (int,float) or not math.isfinite(deadline) or
                self._source_monotonic() >= deadline):
            raise MCPRegistryError('integration_unavailable','Read route unavailable')
        request = json.loads(canonical_json(expected_request))
        validate_request(request)
        # Determine the key before authentication/prepare and before B, never in B.
        key = owner.key(request_id,request['phase'])
        def material(conn):
            denial = self.binding_denial_in(conn,binding,target=target)
            if denial is not None:
                raise MCPRegistryError('integration_unavailable' if denial=='verification_changed' else denial,
                                       'Read binding unavailable')
            spec = read_scope['spec']; p = owner.profile(binding)
            require(not denial and request['request_id'] == request_id and
                    request['capability'] == binding['capability'] and target == read_scope['target'] and
                    digest(read_scope['arguments']) == spec['arguments_digest'] and
                    digest(read_scope['anchor']) == spec['anchor_digest'], 'read_binding_changed')
            for k in ('capability','capability_version','mcp_method','mcp_path'):
                require(request[k] == binding[k], 'read_binding_changed')
            for k in ('source_generation','backend_identity_digest','tenant'):
                require(request[k] == p.data()[k], 'read_profile_changed')
            require([request['start'],request['end']] == spec['phase_windows'][request['phase']] and
                    request['target_digest'] == digest(dict(target=target,anchor_digest=spec['anchor_digest'])),
                    'request_changed')
            if request['phase'] == 'ownership':
                require(digest(request['query_text']) == spec['expected_owner_query_digest'])
            else:
                require(request['capability'] == spec['tool_revision'].split('@')[0])
            row = self._get_in(conn,binding['integration_id'])
            verification = conn.execute('SELECT * FROM mcp_verifications WHERE id=?',(binding['verification_id'],)).fetchone()
            candidates = [c for c in json.loads(verification['observed_json']) if c['name'] == request['capability']
                          and c['version'] == request['capability_version']]
            require(len(candidates) == 1 and candidates[0]['path'] == request['mcp_path'])
            route = FrozenReadRoute(row['endpoint'],request['mcp_method'],request['mcp_path'],row['id'],row['revision'],
                                    verification['id'],verification['digest'],_credential(row))
            context = dict(integration_id=route.integration_id,integration_revision=route.integration_revision,
                verification_id=route.verification_id,verification_digest=route.verification_digest,
                tool_context_digest=context_digest,gateway_startup_id=owner.startup_id,
                gateway_audience=owner.audience,target=target)
            return route,canonical_json(context),p
        try:
            with self._database.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                frozen,context_bytes,profile = material(conn)
            prepared = self._read_transport.prepare(binding=json.loads(canonical_json(binding)),route=frozen,
                record_key=key,expected_request=request,context=json.loads(context_bytes),deadline=deadline)
            require(type(prepared) is PreparedRead and prepared.route == frozen and
                    prepared.binding_bytes == canonical_json(binding) and prepared.record_key_bytes == canonical_json(key)
                    and prepared.request_bytes == canonical_json(request) and prepared.context_bytes == context_bytes)
            require(prepared.authentication.identity == owner.gateway_identity)
            phase_check = prepare_send()
            with self._database.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                denial = authorize_send_in(conn,phase_check=phase_check)
                if denial is not None:
                    raise MCPRegistryError(denial if type(denial) is str and denial else 'integration_unavailable',
                                           'Read gate denied')
                route,context,current_profile = material(conn)
                require((route,context,current_profile) == (frozen,context_bytes,profile) and
                        json.loads(prepared.record_key_bytes) == key == owner.key(request_id,request['phase']))
                self._audit(conn,actor_id=actor_id,integration_id=binding['integration_id'],
                    action='mcp_integration_invoke_authorized',reason='read_phase',before=None,
                    after=dict(phase=request['phase'],expected_executed_request_digest=digest(request)),
                    result='success',request_id=request_id)
                audit_id = conn.execute("SELECT max(id) FROM admin_audit WHERE request_id=? AND "
                    "action='mcp_integration_invoke_authorized'",(request_id,)).fetchone()[0]
                call = conn.execute('SELECT g.expires_at AS grant_expires_at FROM tool_calls c JOIN tool_grants g '
                    "ON g.id=c.tool_grant_id WHERE c.id=? AND c.request_id=? AND c.state='admitted'",
                    (call_id,request_id)).fetchone()
                require(call is not None,'call_mismatch')
                now = self._source_now(); mono = self._source_monotonic()
                wall_deadline = datetime.fromtimestamp(self._clock()+max(0,deadline-mono),timezone.utc).isoformat()
                expires = min((profile.not_after,wall_deadline,
                    datetime.fromtimestamp(call['grant_expires_at'],timezone.utc).isoformat()),key=instant)
                own = owner.ownership_in(conn,call_id=call_id) if request['phase']=='main' else None
                record = dict(version=2,record_key=key,call_id=call_id,binding=binding,read_scope=read_scope,
                    context=json.loads(context_bytes),expected_request=request,record_profile=profile.data(),
                    credential_identity=frozen.credential_identity,
                    b_authorization=dict(audit_ref=audit_id,actor=actor_id,authorized_at=now),
                    ownership=own,expires_at=expires)
                h=owner.record_phase_in(conn,record=record,local_deadline=deadline,monotonic_now=mono)
                self._audit(conn,actor_id=actor_id,integration_id=binding["integration_id"],
                    action="observability_read_phase_record",reason="recorded",before=None,
                    after={"record_digest":h},result="success",request_id=request_id)
                require(self._source_monotonic() < deadline,'budget_exhausted')
                conn.commit()
            require(self._source_monotonic() < deadline,'budget_exhausted')
            raw = self._read_transport.send(prepared=prepared,deadline=deadline)
            with self._database.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                require(material(conn) == (frozen,context_bytes,profile))
                require(self._source_monotonic() < deadline,'budget_exhausted')
                try:
                    read_result(raw,key=key,request=request)
                except ObservabilityReadFailure as exc:
                    error = MCPRegistryError('integration_unavailable','Invalid read response')
                    error.gap = 'invalid_response'
                    predicates = {
                        'invalid_request': 'mcp_failure_invalid_request',
                        'query_rejected': 'mcp_failure_query_rejected',
                        'timeout': 'mcp_failure_timeout',
                        'backend_unavailable': 'mcp_failure_backend_unavailable',
                        'execution_failed': 'mcp_failure_execution_failed',
                        'query_cost_exceeded': 'mcp_failure_query_cost_exceeded',
                    }
                    error.diagnostic = {'stage': {
                        'ownership': 'ownership_response_parse', 'main': 'main_response_parse'}[request['phase']],
                        'predicate': predicates[exc.codes[0]] if len(exc.codes) == 1 else 'mcp_failure_multiple',
                        'field': 'errors'}
                    raise error from None
                except (ValueError,KeyError,TypeError) as exc:
                    error = MCPRegistryError('integration_unavailable','Invalid read response')
                    error.gap = 'invalid_response'
                    # Only codec-owned categories are recognized, never arbitrary error text.
                    categories = {name: name for name in (
                        'response_too_large', 'invalid_json', 'input_too_large', 'input_too_deep',
                        'ambiguous_number', 'duplicate_key', 'invalid_schema', 'noncanonical_response',
                        'read_result_mismatch', 'response_mismatch')}
                    predicate = ('missing_field' if isinstance(exc, KeyError) else
                                 'invalid_type' if isinstance(exc, TypeError) else 'value_rejected')
                    if type(exc) is Invalid and len(exc.args) == 1 and type(exc.args[0]) is str:
                        predicate = categories.get(exc.args[0], predicate)
                    error.diagnostic = {'stage': {
                        'ownership': 'ownership_response_parse', 'main': 'main_response_parse'}[request['phase']], 'predicate': predicate, 'field': 'read_result' if predicate == 'read_result_mismatch' else None}
                    raise error from exc
            return raw
        except MCPRegistryError:
            raise
        except sqlite3.Error as exc:
            raise MCPRegistryError('audit_unavailable','Read transaction unavailable') from exc
        except Exception as exc:
            raise MCPRegistryError('integration_unavailable','Read phase unavailable') from exc

    def resolve_read_record(self, *, lookup_request, authenticated_mcp, observed_peer,
                            lookup_profile, authorize_record_in, deadline, started=None):
        try:
            return self._resolve_read_record(lookup_request=lookup_request,authenticated_mcp=authenticated_mcp,
                observed_peer=observed_peer,lookup_profile=lookup_profile,authorize_record_in=authorize_record_in,
                deadline=deadline,started=started)
        except Exception:
            try:
                remaining = min(12,deadline-self._source_monotonic())
                if remaining > 0:
                    with self._database.connect_existing(remaining_seconds=remaining) as conn:
                        conn.execute('BEGIN IMMEDIATE')
                        self._audit(conn,actor_id=authenticated_mcp,integration_id=None,
                            action='source_record_lookup_denied',reason='record_lookup_denied',before=None,
                            after=None,result='rejected',request_id='source-record-lookup')
                        conn.commit()
            except Exception:
                pass
            raise

    def _resolve_read_record(self, *, lookup_request, authenticated_mcp, observed_peer,
                             lookup_profile, authorize_record_in, deadline, started):
        owner = self._read_authority
        start = self._source_monotonic() if started is None else started
        lookup = lookup_value(record_bytes(lookup_request,limit=16384))
        def remaining():
            t = self._source_monotonic()
            if not all(type(v) in (int,float) and math.isfinite(v) for v in (t,start,deadline)) or not start <= t < deadline:
                raise MCPRegistryError('integration_unavailable','Lookup expired')
            return min(12,deadline-t)
        if type(owner) is not ObservabilityReadAuthority or not callable(authorize_record_in):
            raise MCPRegistryError('integration_unavailable','Lookup unavailable')
        profiles = [p for p in owner.record_profiles if type(p) is RecordProfile and
            p.profile_id == lookup_profile.profile_id and p.revision == lookup_profile.revision and
            p.mcp_identity == authenticated_mcp and p.mcp_peer == observed_peer.identity and
            p.mcp_peer_profile_id == observed_peer.profile_id and p.mcp_peer_profile_revision == observed_peer.profile_revision]
        with self._database.connect_existing(remaining_seconds=remaining()) as conn:
            try:
                conn.execute('BEGIN IMMEDIATE'); remaining()
                requester = dict(identity=authenticated_mcp,peer=observed_peer.identity,
                    profile_id=observed_peer.profile_id,profile_revision=observed_peer.profile_revision)
                found = []
                for p in profiles:
                    try:
                        found.append(owner.read_phase_in(conn,key=lookup['record_key'],requester=requester,profile=p,
                            now=self._source_now(),monotonic_now=self._source_monotonic()))
                    except ValueError:
                        continue
                require(len(found) == 1,'record_unavailable')
                record,original_deadline = found[0]; p = record['record_profile']; now = self._source_now()
                u0 = min(lookup['remaining_microseconds'],math.floor((original_deadline-start)*1e6),
                    math.floor((instant(record['expires_at'])-instant(now))*1e6)-p['clock_error_microseconds'])
                denial = self.binding_denial_in(conn,record['binding'],target=record['read_scope']['target'])
                row = self._get_in(conn,record['binding']['integration_id'])
                denial = denial or authorize_record_in(conn,record=record,now=self._clock())
                require(not denial and _credential(row).identity == record['credential_identity'] and u0 >= 1,
                        'record_current_gate_denied')
                try:
                    owner.claim_phase_in(conn,record=record,lookup=lookup,
                        requester=authenticated_mcp+':'+record_digest(requester),now=now)
                except sqlite3.IntegrityError as exc:
                    raise MCPRegistryError('record_already_resolved','Lookup claim denied') from exc
                self._audit(conn,actor_id=authenticated_mcp,integration_id=record['binding']['integration_id'],
                    action='source_record_lookup',reason='claimed',before=None,
                    after=dict(record_digest=record_digest(record),lookup_id=lookup['lookup_id']),
                    result='success',request_id=lookup['record_key']['request_id'])
                remaining(); conn.commit()
            except BaseException:
                if conn.in_transaction: conn.rollback()
                raise
        remaining()
        lease = u0-math.ceil((self._source_monotonic()-start)*1e6)
        require(lease >= 1,'lookup_response_late')
        return dict(version=2,lookup_request_digest=record_digest(lookup),lookup_id=lookup['lookup_id'],
                    record_digest=record_digest(record),record=record,valid_for_microseconds=lease)
