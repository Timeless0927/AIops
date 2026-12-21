"""Frozen scoped observations, explicit phase materials and bounded projections."""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from aiops.contracts.dsh import validate, canonical_json
from .resource_authorization import AuthorizedReadScope, ResourceReadError
from .chat_content_safety import contains_sensitive, redact
from .mcp_registry import MCPRegistryError
from aiops.contracts.observability_source import digest
from .observability_read_authority import read_result
from .observability_read_results import (ResponseRejected, facade_data, owner_rows,
    project_metrics, project_logs, window_diagnostic)
from .observability_read_queries import (
    Gap as Gap, ObservationReadError as ObservationReadError, Ownership as Ownership,
    RenderedQuery as RenderedQuery, ownership_snapshot as ownership_snapshot,
    render_query as render_query, executed_request,
)


@dataclass(frozen=True)
class ReadPlan:
    configuration: bytes
    material: object
    ownership_request: bytes
    deadline: float


@dataclass(frozen=True)
class PreparedObservation:
    """Original signed materials and owner-validated identity, pending Tx B."""
    fact_bytes: bytes
    acceptance_digest: str
    ownership_bytes: bytes
    plan: ReadPlan
    requests: bytes
    envelopes: tuple[bytes, ...]
    main_skipped: str | None = None

    @property
    def fact(self):
        return json.loads(self.fact_bytes)

    @property
    def expected(self):
        return tuple((k, digest(v)) for k,v in sorted(json.loads(self.requests).items()))


class ObservabilityReads:
    """Scoped projection and replay on the request authority public Interface."""
    def __init__(self, registry, *, audit, clock, monotonic, fact_id):
        self._registry, self._database, self._audit = registry, registry.database, audit
        self._clock, self._monotonic, self._fact_id = clock, monotonic, fact_id

    def _now(self):
        return datetime.fromtimestamp(self._clock(), timezone.utc).isoformat().replace('+00:00', 'Z')

    def prepare(self, scope, tool, arguments, frozen, anchor_created, request_id, *,
                anchor, tool_revision, context_digest, deadline):
        """Freeze before Tx A, after local authorization and budget checks."""
        if (not isinstance(scope, AuthorizedReadScope) or scope.workload_kind != 'Deployment' or
                scope.resource_type_revision != 'k8s.deployment@1' or self._monotonic() >= deadline or
                not isinstance(anchor, dict) or not anchor_created or any(scope.identity.get(k) != v for k,v in
                    dict(cluster_id=scope.cluster_id,namespace=scope.namespace,workload_name=scope.workload_name,
                         workload_kind=scope.workload_kind).items())):
            raise ObservationReadError('scope_unverifiable', 'deployment_identity_unverified', diagnostic=
                {'stage': 'read_prepare', 'predicate': 'deployment_identity_unverified', 'field': None})
        args, now = copy.deepcopy(arguments), self._now()
        window = render_query(tool, args, namespace=scope.namespace, deployment=scope.workload_name,
                              pods=(args.get('pod_name', scope.workload_name),), now=now)
        owner_query = render_query('ownership', {'start':window.start,'end':window.end},
            namespace=scope.namespace, deployment=scope.workload_name, now=now)
        target = dict(resource_type=scope.resource_type_revision, identity=dict(scope.identity))
        try:
            with self._database.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                bindings, policy = self._registry.observation_material_in(conn, frozen,
                    capability=tool, target=target, now=self._now())
        except MCPRegistryError as exc:
            raise ObservationReadError(exc.code, 'integration_scope_unverified') from None
        spec = dict(tool_revision=tool_revision, arguments_digest=digest(args), namespace=scope.namespace,
            deployment_uid=anchor['metadata']['uid'], deployment_name=scope.workload_name,
            deployment_created_at=anchor_created, binding_fingerprint=scope.binding_fingerprint,
            anchor_digest=digest(anchor), window_start=window.start, window_end=window.end,
            expected_owner_query_digest=digest(owner_query.query), phase_windows={
                'ownership':[owner_query.start,owner_query.end], 'main':[window.start,window.end]})
        try:
            material = self._registry.prepare_read(capability=tool, bindings=bindings, target=target, spec=spec,
                actor_id=scope.actor_id, request_id=request_id, context_digest=context_digest, deadline=deadline)
        except MCPRegistryError as exc:
            raise ObservationReadError(exc.code, 'integration_scope_unverified') from None
        config = canonical_json(dict(tool=tool, arguments=args, anchor=anchor, now=now, spec=spec, target=target,
            context_digest=context_digest, request_id=request_id, bindings=bindings))
        provisional = ReadPlan(config, material, b'', deadline)
        request = self._request(provisional, owner_query, 'ownership')
        return ReadPlan(config, material, canonical_json(request), deadline)

    def _request(self, plan, rendered, phase, ownership_digest=None):
        c = json.loads(plan.configuration)
        capability = 'query_metrics' if phase == 'ownership' else c['tool']
        binding = c['bindings'][capability]
        profile = self._registry.read_authority.profile(binding)
        route = dict(binding,source_generation=profile.source_generation,
                     backend_identity_digest=profile.backend_identity_digest,tenant=profile.tenant,
                     target_digest=digest(dict(target=c['target'],anchor_digest=c['spec']['anchor_digest'])))
        return executed_request(rendered,route,request_id=c['request_id'],phase=phase,ownership_digest=ownership_digest)

    def _invoke(self, scope, plan, request, prepare_phase, hook, call_id):
        c = json.loads(plan.configuration)
        phase, expected = request['phase'], digest(request)
        def prepare_send():
            return prepare_phase(phase, expected, plan.deadline, source_check=plan.material)
        def authorize_send_in(conn, *, phase_check):
            return hook(conn, phase_check=phase_check, phase=phase, expected=expected,
                        now=self._clock(), monotonic_now=self._monotonic())
        return self._registry.invoke_read_phase(c['bindings'][request['capability']], request,
            target=c['target'], actor_id=scope.actor_id, request_id=c['request_id'],
            source_check=plan.material,
            context_digest=c['context_digest'], deadline=plan.deadline,
            call_id=call_id, read_scope={k:c[k] for k in ('arguments','anchor','spec','target')},
            prepare_send=prepare_send, authorize_send_in=authorize_send_in)

    def read(self, scope, tool, arguments, bindings, anchor_created, request_id, *,
             plan, call_id, prepare_phase, pre_dispatch_in):
        query, count = '', 0
        diagnostic, phase_wire, phase_request = None, None, None
        stage = 'read_plan'
        try:
            if type(plan) is not ReadPlan or self._monotonic() >= plan.deadline:
                raise ObservationReadError('integration_unavailable', diagnostic=
                    {'stage': 'read_plan', 'predicate': 'invalid_or_expired_plan', 'field': None})
            c = json.loads(plan.configuration)
            if c['tool'] != tool or c['arguments'] != arguments or c['request_id'] != request_id:
                raise ObservationReadError('invalid_request', diagnostic=
                    {'stage': 'read_plan', 'predicate': 'call_mismatch', 'field': None})
            own_request = json.loads(plan.ownership_request)
            query = own_request['query_text']
            stage = 'ownership_invoke'
            own_wire = self._invoke(scope, plan, own_request, prepare_phase, pre_dispatch_in, call_id)
            stage = 'ownership_response_parse'
            raw = read_result(own_wire,key=self._registry.read_authority.key(request_id,'ownership'),request=own_request)
            phase_wire, phase_request = own_wire, own_request
            stage = 'ownership_response_validation'
            rows = owner_rows(facade_data(raw, 'query_metrics', request_id), end=own_request['end'])
            stage = 'ownership_check'
            ownership = ownership_snapshot(rows,namespace=scope.namespace,deployment=scope.workload_name,
                anchor_created=anchor_created,start=c['spec']['window_start'],end=c['spec']['window_end'])
            if isinstance(ownership,Gap):
                raise ObservationReadError('scope_unverifiable',ownership.reason, diagnostic=
                    {'stage': 'ownership_check', 'predicate': 'snapshot_rejected', 'field': None})
            if 'pod_name' in arguments and arguments['pod_name'] not in ownership.pods:
                raise ObservationReadError('scope_unverifiable','pod_not_in_scope', diagnostic=
                    {'stage': 'ownership_check', 'predicate': 'pod_not_in_scope', 'field': 'pod_name'})
            stage = 'ownership_retain'
            with self._database.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                owned = self._registry.read_authority.retain_ownership_in(conn,call_id=call_id,request=own_request,
                    response=own_wire,ownership=ownership,now=self._now(),monotonic_now=self._monotonic())
                self._audit.insert_in(conn,actor_id=scope.actor_id,target_type="deployment_target",
                    target_id=scope.deployment_target_id,action="observability_read_ownership",reason="retained",
                    before=None,after={"ownership_digest":owned["digest"]},result="success",request_id=request_id)
                conn.commit()
            requests, envelopes = dict(ownership=own_request),dict(ownership=own_wire)
            skipped = None
            if not ownership.pods:
                # Before main render/_request/_invoke: never issue an empty regex selector.
                rendered = self._empty_query(c)
                raw = None
                skipped = 'empty_scope'
            else:
                stage = 'query_render'
                rendered = render_query(tool,arguments,namespace=scope.namespace,deployment=scope.workload_name,
                                        pods=ownership,now=c['now'])
                request = self._request(plan,rendered,'main',owned['digest'])
                query = rendered.query
                stage = 'main_invoke'
                main_wire = self._invoke(scope,plan,request,prepare_phase,pre_dispatch_in,call_id)
                stage = 'main_response_parse'
                raw = read_result(main_wire,key=self._registry.read_authority.key(request_id,'main'),request=request)
                phase_wire, phase_request = main_wire, request
                requests['main'],envelopes['main'] = request,main_wire
            stage = 'read_accept'
            with self._database.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                acceptance = self._registry.read_authority.validate_accept_in(conn,call_id=call_id,requests=requests,
                    responses=envelopes,ownership=owned,now=self._now(),monotonic_now=self._monotonic())
            stage = 'metrics_project' if tool == 'query_metrics' else 'logs_project'
            fact = self._project(scope,tool,arguments,c['bindings'][tool],ownership,rendered,
                                 raw,request_id,self._fact_id(),self._now())
            if self._monotonic() >= plan.deadline:
                raise ObservationReadError('integration_unavailable')
            return PreparedObservation(canonical_json(fact),acceptance,canonical_json(owned),plan,canonical_json(requests),
                                       tuple(envelopes.values()),skipped)
        except ResponseRejected as exc:
            error, count = ObservationReadError(exc.code, exc.gap,
                diagnostic={**exc.diagnostic, 'stage': stage}), exc.count
            diagnostic = window_diagnostic(exc.window, phase_wire, phase_request, call_id)
        except (ResourceReadError, MCPRegistryError) as exc:
            error = ObservationReadError(exc.code, getattr(exc, 'gap', None),
                diagnostic=getattr(exc, 'diagnostic', None))
        except sqlite3.Error:
            raise ObservationReadError('audit_unavailable') from None
        except (ValueError, TypeError, KeyError, RuntimeError, OverflowError):
            error = ObservationReadError('integration_unavailable', 'invalid_response')
        if error.diagnostic is None:
            error.diagnostic = {'stage': stage, 'predicate': 'value_rejected', 'field': None}
        try:
            with self._database.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                self._audit.insert_in(conn, actor_id=scope.actor_id, target_type='deployment_target',
                    target_id=scope.deployment_target_id, action='observability_read_denied',
                    reason=error.gap or error.code, before=None, after={
                        'rendered_digest':hashlib.sha256(query.encode()).hexdigest(), 'out_of_scope_count':count,
                        'diagnostic':error.diagnostic,
                        **({'window_rejection':diagnostic} if diagnostic is not None else {})},
                    result='rejected', request_id=request_id)
        except Exception:
            raise ObservationReadError('audit_unavailable') from None
        raise error

    def accept_in(self, conn, prepared, *, scope, call_id, request_id, now):
        """Recheck original authenticated bytes and deterministic fact projection in Tx B."""
        if type(prepared) is not PreparedObservation:
            raise ObservationReadError('integration_unavailable')
        c = json.loads(prepared.plan.configuration)
        requests = json.loads(prepared.requests)
        envelopes = dict(zip(('ownership','main'),prepared.envelopes))
        owned = json.loads(prepared.ownership_bytes)
        try:
            result = self._registry.read_authority.validate_accept_in(conn,call_id=call_id,requests=requests,
                responses=envelopes,ownership=owned,now=now,monotonic_now=self._monotonic())
        except (ValueError,KeyError,TypeError):
            raise ObservationReadError('integration_unavailable','integration_scope_unverified') from None
        if result != prepared.acceptance_digest:
            raise ObservationReadError('integration_unavailable','invalid_response')
        raw_o = read_result(envelopes['ownership'],key=self._registry.read_authority.key(request_id,'ownership'),
                            request=requests['ownership'])
        rows = owner_rows(facade_data(raw_o,'query_metrics',request_id),end=requests['ownership']['end'])
        ownership = ownership_snapshot(rows,namespace=scope.namespace,deployment=scope.workload_name,
            anchor_created=c['spec']['deployment_created_at'],start=c['spec']['window_start'],end=c['spec']['window_end'])
        if type(ownership) is not Ownership or sorted(ownership.pods) != owned['pods'] or sorted(ownership.reused) != owned['reused'] or sorted(ownership.gaps) != owned['gaps']:
            raise ObservationReadError('scope_unverifiable','owner_unresolved')
        if not ownership.pods:
            if prepared.main_skipped != 'empty_scope' or 'pod_name' in c['arguments']:
                raise ObservationReadError('scope_unverifiable','pod_not_in_scope')
            rendered,raw_m = self._empty_query(c),None
        else:
            if prepared.main_skipped is not None:
                raise ObservationReadError('integration_unavailable')
            rendered = render_query(c['tool'],c['arguments'],namespace=scope.namespace,
                deployment=scope.workload_name,pods=ownership,now=c['now'])
            expected = self._request(prepared.plan,rendered,'main',owned['digest'])
            if requests['main'] != expected:
                raise ObservationReadError('integration_unavailable','invalid_response')
            raw_m = read_result(envelopes['main'],key=self._registry.read_authority.key(request_id,'main'),request=expected)
        fact = prepared.fact
        replay = self._project(scope, c['tool'], c['arguments'], c['bindings'][c['tool']], ownership,
            rendered, raw_m, request_id, fact['fact_id'], fact['observed_at'])
        if canonical_json(replay) != prepared.fact_bytes:
            raise ObservationReadError('integration_unavailable', 'invalid_response')
        return result

    @staticmethod
    def _empty_query(c):
        spec = c['spec']
        # This descriptor explicitly names a skipped main; no backend request is invented.
        identity = dict(main_skipped='empty_scope',tool=c['tool'],arguments=c['arguments'],
                        window=[spec['window_start'],spec['window_end']],pods=[])
        duration = int(c['arguments'].get('window','1h' if c['tool']=='query_metrics' else '15m')[:-1])
        duration *= 60 if c['arguments'].get('window','1h' if c['tool']=='query_metrics' else '15m').endswith('m') else 3600
        return RenderedQuery(canonical_json(identity).decode(),spec['window_start'],spec['window_end'],
                             max(15,duration//60) if c['tool']=='query_metrics' else None)

    def _project(self, scope, tool, args, bound, ownership, rendered, raw, request_id, fact_id, now):
        effective = frozenset({args['pod_name']}) if 'pod_name' in args else ownership.pods
        if raw is None:
            empty = (dict(series=[],returned_series=0,series_count=0) if tool=='query_metrics' else
                     dict(mode='raw_page',raw_lines=[],returned_lines=0,line_count=0,total_matched=0))
            payload = empty,False
        else:
            payload = facade_data(raw,tool,request_id)
        if tool == 'query_metrics':
            data,gaps = project_metrics(payload,args['metric'],scope.namespace,scope.workload_name,
                effective,rendered.start,rendered.end,rendered.step_seconds)
        else:
            data,gaps = project_logs(payload,scope.namespace,effective,args,rendered.start,rendered.end)
        gaps = sorted(set(gaps) | set(ownership.gaps))
        query = rendered.query
        display = redact(query)
        if contains_sensitive(display): display = '[REDACTED]'
        fact = dict(fact_id=fact_id, query_type='prometheus.metric.v1' if tool == 'query_metrics' else 'loki.logs.v1',
            deployment_target_id=scope.deployment_target_id, binding_fingerprint=scope.binding_fingerprint,
            observed_at=now, source={k:bound[k] for k in ('integration_id','integration_revision','capability_version')},
            scope=dict(cluster_id=scope.cluster_id, namespace=scope.namespace, deployment=scope.workload_name,
                pods_digest=digest(sorted(effective)), pod_count=len(effective), owner_scrape_interval_seconds=15),
            query=dict(rendered_digest=hashlib.sha256(query.encode()).hexdigest(), start=rendered.start, end=rendered.end,
                **({'step_seconds':rendered.step_seconds} if rendered.step_seconds else {}),
                **({'rendered':display} if len(display.encode()) <= 1024 else {})), gaps=gaps, data=data)
        maximum = (12 if tool == 'query_metrics' else 24) * 1024
        while len(canonical_json(fact)) > maximum and tool == 'query_logs' and data['lines']:
            data['lines'].pop()
            data['omitted_lines'] += 1
            if 'logs_truncated' not in gaps: gaps.append('logs_truncated')
        if len(canonical_json(fact)) > maximum:
            raise ObservationReadError('integration_unavailable', 'output_truncated')
        return validate('DshObservabilityToolFact', fact)
