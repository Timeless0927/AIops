"""Public-interface checks for Gateway observation reads; no source I/O."""
import pytest

from apps.aiops_k8s_gateway.observability_reads import (
    Gap, ObservationReadError, Ownership, ownership_snapshot, render_query,
)
from tests.observability_read_fixtures import (
    START, END, END_SECONDS, ANCHOR, CREATED, owner_row, owner_rows,
)

NOW = "2026-11-01T12:00:00.123456789Z"


@pytest.mark.parametrize("arguments,start,end", [
    ({}, "2026-11-01T11:45:00.123Z", "2026-11-01T12:00:00.123Z"),
    ({"end": NOW}, "2026-11-01T11:45:00.123456789Z", NOW),
])
def test_render_golden_literal_logs_and_fixed_errors(arguments, start, end):
    result = render_query("query_logs", {"contains": ['"} or {namespace=~".+"}', r'a\b', '|='],
        "exclude": ["quiet"], "errors_only": True, **arguments}, namespace="shop", deployment="api.v1",
        pods=["api.v1-a-b"], now=NOW)
    assert result.query == r'{namespace="shop", pod=~"api\\.v1\\-a\\-b"} |= "\"} or {namespace=~\".+\"}" |= "a\\b" |= "|=" != "quiet" |~ "(?i)(error|exception|fatal|panic)"'
    assert result.limit == 21
    assert result.start == start
    assert result.end == end


@pytest.mark.parametrize("metric,source", [
    ("pod_ready", "kube_pod_status_ready"), ("pod_restarts", "kube_pod_container_status_restarts_total"),
    ("container_waiting", "kube_pod_container_status_waiting_reason"),
    ("container_last_terminated", "kube_pod_container_status_last_terminated_reason"),
    ("deployment_available_replicas", "kube_deployment_status_replicas_available"),
    ("http_request_rate", "http_requests_total"), ("http_5xx_rate", "http_requests_total"),
    ("http_latency_p95", "http_request_duration_seconds_bucket"),
])
def test_render_fixed_metrics(metric, source):
    value = render_query("query_metrics", {"metric": metric}, namespace="shop", deployment="api",
                         pods=["api-a-b"], now=NOW)
    assert value.query.startswith("label_replace(")
    assert value.query.endswith(', "__name__", "' + source + '", "", "")')
    assert value.max_series == 30 and value.step_seconds == 60


@pytest.mark.parametrize("field", ["query", "promql", "namespace", "selector", "integration_id", "endpoint", "scope"])
def test_render_rejects_scope_and_query_injection(field):
    with pytest.raises(ObservationReadError) as error:
        render_query("query_logs", {field: "other"}, namespace="shop", deployment="api", now=NOW)
    assert error.value.code == "invalid_request"


@pytest.mark.parametrize("literal", ["\x00", "a\n", "\x1f", "\x7f"])
def test_render_rejects_control_literals(literal):
    with pytest.raises(ObservationReadError) as error:
        render_query("query_logs", {"contains": [literal]}, namespace="shop", deployment="api", now=NOW)
    assert error.value.code == "invalid_request"


@pytest.mark.parametrize("end", ["2026-11-01T12:00:00.123456790Z", "2026-10-25T12:00:00.123456788Z"])
def test_render_window_uses_controlled_clock(end):
    with pytest.raises(ObservationReadError) as error:
        render_query("query_logs", {"end": end}, namespace="shop", deployment="api", now=NOW)
    assert error.value.code == "invalid_request"


@pytest.mark.parametrize('arguments,expected', [
    ({'contains': ['private-dto-value\n'], 'end': 'private-invalid-time'},
     {'stage': 'input_dto', 'predicate': 'arguments_rejected', 'field': None}),
    ({'end': '2026-11-02T12:00:00Z'},
     {'stage': 'query_render', 'predicate': 'end_out_of_range', 'field': 'end'}),
])
def test_render_first_refusal_has_only_known_diagnostic_fields(arguments, expected):
    with pytest.raises(ObservationReadError) as error:
        render_query('query_logs', arguments, namespace='shop', deployment='api', pods=['api-a-b'], now=NOW)
    assert error.value.code == 'invalid_request' and error.value.gap is None
    assert error.value.diagnostic == expected
    assert 'private-' not in str(error.value.diagnostic)


def test_render_ownership_fixed_window_and_escaped_deployment():
    result = render_query("ownership", {"start": "2026-11-01T11:00:00Z", "end": "2026-11-01T12:00:00Z"},
                          namespace="shop", deployment="api.v1", now=NOW)
    assert result.max_series == 200 and result.step_seconds == 60
    assert result.query.count('"aiops_part"') == 7
    assert 'owner_name="api.v1"' in result.query
    assert 'owner_name=~"api\\\\.v1-[a-z0-9]+"' in result.query
    assert '[3900s]' in result.query
    assert result.start == "2026-11-01T11:59:00Z"

def snapshot(rows=None, **changes):
    options = dict(namespace="shop", deployment="api", anchor_created=ANCHOR,
                   start=START, end=END)
    options.update(changes)
    return ownership_snapshot(owner_rows() if rows is None else rows, **options)


def test_ownership_controlled_fixture_full_precision_offset():
    assert snapshot() == Ownership(frozenset({"api-a-b"}), frozenset(), ())


@pytest.mark.parametrize("change", [
    {"owner_is_controller": "false"}, {"aiops_part": "unknown"}, {"extra": "bad"},
    {"job": "annotated-pods"}, {"namespace": "another"}, {"owner_kind": "StatefulSet"},
])
def test_owner_rows_strict_labels(change):
    rows = owner_rows()
    rows[0]["metric"].update(change)
    assert snapshot(rows) == Gap("owner_snapshot_invalid")


def test_owner_rows_two_controllers_even_when_other_controller_outside_scope():
    rows = owner_rows() + [owner_row("pod_owner", pod="api-a-b", owner_kind="ReplicaSet",
                                   owner_name="api-x", owner_is_controller="true")]
    assert snapshot(rows) == Gap("owner_snapshot_invalid")


def test_cross_team_prefix_is_only_prefilter():
    rows = owner_rows() + [
        owner_row("rs_owner", replicaset="api-x1", owner_kind="Deployment", owner_name="other", owner_is_controller="true"),
        owner_row("pod_owner", pod="api-x1-c", owner_kind="ReplicaSet", owner_name="api-x1", owner_is_controller="true"),
        owner_row("pod_uid", pod="api-x1-c", uid="other-uid"),
    ]
    assert snapshot(rows) == Ownership(frozenset({"api-a-b"}), frozenset(), ())


@pytest.mark.parametrize('condition', [None, 'pod_uid', 'pod_owner', 'rs_owner',
                                      'rs_created_min', 'rs_created_max', 'reused_uid', 'reused_rs'])
def test_sampled_candidates_keep_only_confirmed_pods_and_real_gaps(condition):
    extra = [owner_row('rs_owner', replicaset='api-x', owner_kind='Deployment',
                       owner_name='api', owner_is_controller='true'),
             owner_row('pod_owner', pod='api-x-c', owner_kind='ReplicaSet',
                       owner_name='api-x', owner_is_controller='true'),
             owner_row('pod_uid', pod='api-x-c', uid='uid-extra'),
             owner_row('rs_created_min', '1793419300', replicaset='api-x'),
             owner_row('rs_created_max', '1793419300', replicaset='api-x')]
    if condition == 'reused_uid':
        extra.append(owner_row('pod_uid', pod='api-x-c', uid='uid-reused'))
    elif condition == 'reused_rs':
        extra[-1]['first_value'][1] = extra[-1]['last_value'][1] = '1793419400'
    else:
        extra = [row for row in extra if row['metric']['aiops_part'] != condition]
    result = snapshot(owner_rows() + extra)
    if condition is None:
        assert result == Ownership(frozenset({'api-a-b', 'api-x-c'}), frozenset(), ())
    else:
        reused = frozenset({'api-x-c'}) if condition.startswith('reused_') else frozenset()
        gaps = ('name_reused', 'owner_unresolved') if reused else ('owner_unresolved',)
        assert result == Ownership(frozenset({'api-a-b'}), reused, gaps)


@pytest.mark.parametrize('part',['pod_uid','rs_created_min','rs_created_max'])
def test_missing_scope_relation_excludes_pod(part):
    result=snapshot([r for r in owner_rows() if r['metric']['aiops_part'] != part])
    assert result.pods==frozenset() and result.gaps==('owner_unresolved',)


def test_empty_confirmed_set_is_not_history_completeness():
    result=snapshot([r for r in owner_rows() if r['metric']['aiops_part'].startswith('dep_created')])
    assert result.pods==frozenset() and result.gaps==('owner_unresolved',)


@pytest.mark.parametrize("part", ["pod_uid", "rs_created_max"])
def test_name_reused_uid_or_replicaset_creation(part):
    rows = owner_rows()
    if part == "pod_uid":
        rows.append(owner_row("pod_uid", pod="api-a-b", uid="uid-two"))
    else:
        for row in rows:
            if row["metric"]["aiops_part"] == part:
                row["first_value"][1] = row["last_value"][1] = "1793419400"
    assert snapshot(rows) == Ownership(frozenset(), frozenset({"api-a-b"}),("name_reused","owner_unresolved"))


@pytest.mark.parametrize("anchor", [None, "", "bad"])
def test_deployment_identity_missing_anchor(anchor):
    assert snapshot(anchor_created=anchor) == Gap("deployment_identity_unverified")


def test_deployment_identity_missing_created_metric():
    rows = [row for row in owner_rows() if row["metric"]["aiops_part"] != "dep_created_max"]
    assert snapshot(rows) == Gap("deployment_identity_unverified")


@pytest.mark.parametrize("value,reason", [
    ("1793419200.987654321", "deployment_recreated"),
    ("1793419200", "deployment_identity_unverified"),
    ("1793419201", "deployment_recreated"),
])
def test_deployment_precision_never_rounds(value, reason):
    rows = owner_rows()
    for row in rows:
        if row["metric"]["aiops_part"].startswith("dep_created"):
            row["first_value"][1] = row["last_value"][1] = value
    assert snapshot(rows) == Gap(reason)


def test_deployment_identity_recreated_within_window():
    rows = owner_rows()
    rows[6]["first_value"][1] = rows[6]["last_value"][1] = "1793419200.987654321"
    assert snapshot(rows) == Gap("deployment_recreated")


def test_deployment_precision_more_than_default_decimal_context():
    precise = "1793419200.123456789012345678901234567890123456789"
    rows = owner_rows()
    for row in rows:
        if row["metric"]["aiops_part"].startswith("dep_created"):
            row["first_value"][1] = row["last_value"][1] = precise
    assert snapshot(rows, anchor_created="2026-10-31T04:00:00.123456789012345678901234567890123456789Z") == Ownership(frozenset({"api-a-b"}), frozenset(), ())


def test_owner_rows_ignore_pre_end_only_after_validating_labels():
    stale = owner_row("pod_owner", pod="api-a-old", owner_kind="ReplicaSet", owner_name="api-a", owner_is_controller="true")
    stale["first_value"][0] = stale["last_value"][0] = END_SECONDS - 60
    assert snapshot(owner_rows() + [stale]) == snapshot()
    stale["metric"]["namespace"] = "other"
    assert snapshot(owner_rows() + [stale]) == Gap("owner_snapshot_invalid")


@pytest.mark.parametrize("value", ["NaN", "Infinity", True, -1, 1.5])
def test_owner_rows_malformed_numeric_values(value):
    rows = owner_rows()
    rows[0]["first_value"][1] = rows[0]["last_value"][1] = value
    assert snapshot(rows) == Gap("owner_snapshot_invalid")


def test_owner_rows_too_many_pods():
    rows = owner_rows()
    for i in range(50):
        rows += [owner_row("pod_owner", pod=f"api-a-p{i}", owner_kind="ReplicaSet", owner_name="api-a", owner_is_controller="true"),
                 owner_row("pod_uid", pod=f"api-a-p{i}", uid=f"uid-{i}")]
    assert snapshot(rows) == Gap("too_many_objects")


def test_render_length_boundaries_fifty_long_pods():
    names = ["a" * 63 + "." + "b" * 63 + "." + "c" * 63 + "." + "d" * 58 + str(i).zfill(3) for i in range(50)]
    with pytest.raises(ObservationReadError) as error:
        render_query("query_logs", {}, namespace="shop", deployment="api", pods=names, now=NOW)
    assert error.value.code == "query_too_large"
    names = [("a." * 125) + str(i).zfill(3) for i in range(50)]
    with pytest.raises(ObservationReadError) as error:
        render_query("query_metrics", {"metric": "pod_ready"}, namespace="shop", deployment="api", pods=names, now=NOW)
    assert error.value.code == "query_too_large"


def test_render_safe_single_pod_uses_equality():
    rendered = render_query("query_metrics", {"metric": "pod_ready", "pod_name": "api-a-b"},
                            namespace="shop", deployment="api", pods=["api-a-b"], now=NOW)
    assert 'pod="api-a-b"' in rendered.query and 'pod=~' not in rendered.query


@pytest.mark.parametrize("name", ["another-team", "not-present"])
def test_pod_not_in_scope_identical_errors(name):
    with pytest.raises(ObservationReadError) as error:
        render_query("query_logs", {"pod_name": name}, namespace="shop", deployment="api", pods=["api-a-b"], now=NOW)
    assert (error.value.code, error.value.gap, str(error.value)) == ("scope_unverifiable", "pod_not_in_scope", "Observation could not be verified")


def test_name_reused_safe_pod_can_be_queried_individually():
    owner = Ownership(frozenset({"api-a-b", "api-a-c"}), frozenset({"api-a-b"}))
    rendered = render_query("query_logs", {"pod_name": "api-a-c"}, namespace="shop", deployment="api", pods=owner, now=NOW)
    assert 'pod="api-a-c"' in rendered.query
    assert 'api-a-b' not in render_query("query_logs", {}, namespace="shop",deployment="api",pods=owner,now=NOW).query
    for arguments, gap in [({"pod_name": "api-a-b"}, "pod_not_in_scope"),
                           ({"pod_name": "other"}, "pod_not_in_scope")]:
        with pytest.raises(ObservationReadError) as error:
            render_query("query_logs", arguments, namespace="shop", deployment="api", pods=owner, now=NOW)
        assert (error.value.code, error.value.gap, str(error.value)) == (
            "scope_unverifiable", gap, "Observation could not be verified")


def test_render_empty_pods_never_renders_an_empty_broad_selector():
    with pytest.raises(ObservationReadError) as error:
        render_query("query_logs", {}, namespace="shop", deployment="api", now=NOW)
    assert error.value.gap == "owner_unresolved"


def test_owner_rows_response_bounds():
    with pytest.raises(ObservationReadError) as error:
        snapshot(owner_rows() * 29)
    assert (error.value.code, error.value.gap) == ("integration_unavailable", "invalid_response")
    rows = owner_rows()
    rows[0]["metric"].update({f"extra{i}": "x" for i in range(11)})
    with pytest.raises(ObservationReadError) as error:
        snapshot(rows)
    assert error.value.code == "integration_unavailable"


def test_deployment_precision_float_source_is_unverified():
    rows = owner_rows()
    for row in rows:
        if row["metric"]["aiops_part"].startswith("dep_created"):
            row["first_value"][1] = row["last_value"][1] = 1793419200.1234567
    assert snapshot(rows) == Gap("deployment_identity_unverified")


def test_owner_rows_facade_numeric_timestamp_and_indicator():
    rows = owner_rows()
    for row in rows:
        row["first_value"][0] = row["last_value"][0] = float(END_SECONDS)
        if row["metric"]["aiops_part"] in {"pod_owner", "rs_owner", "pod_uid"}:
            row["first_value"][1] = row["last_value"][1] = 1.0
    assert snapshot(rows) == Ownership(frozenset({"api-a-b"}), frozenset(), ())


@pytest.mark.parametrize("end", ["2026-11-01T12:00:00+00:99", "2026-11-01T12:00:00+24:00",
                                 "2026-11-01T12:00:00+01:60", "2026-11-01T12:00:00-01:60"])
def test_render_rejects_invalid_offset(end):
    with pytest.raises(ObservationReadError) as error:
        render_query("query_logs", {"end": end}, namespace="shop", deployment="api", pods=["api-a-b"], now=NOW)
    assert error.value.code == "invalid_request"


def test_deployment_identity_rejects_invalid_offset_anchor():
    assert snapshot(anchor_created="2026-10-31T05:00:00.123456789+01:60") == Gap("deployment_identity_unverified")


def test_executed_descriptor_preserves_prom_precision_and_loki_extra_line():
    from apps.aiops_k8s_gateway.observability_read_queries import executed_request
    from aiops.contracts.observability_source import validate_request
    binding=dict(capability='query_metrics',capability_version='1',mcp_method='POST',mcp_path='/query_metrics',
        source_generation='g',backend_identity_digest='a'*64,target_digest='b'*64,tenant=None)
    exact='2026-11-01T12:00:00.12345678901234567890123456789Z'
    rendered=render_query('query_metrics',{'metric':'pod_ready','end':exact},namespace='shop',deployment='api',pods=['api-a-b'],now=exact)
    descriptor=executed_request(rendered,binding,request_id='r',phase='main',ownership_digest='c'*64)
    assert descriptor['backend_request']['query_parameters']['end']=='1793534400.12345678901234567890123456789'
    assert descriptor['backend_request']['query_parameters']['start']=='1793530800.12345678901234567890123456789'
    assert descriptor['step_seconds']=='60'
    assert validate_request(descriptor)
    owner=render_query('ownership',{'start':rendered.start,'end':rendered.end},namespace='shop',deployment='api',now=exact)
    owner_descriptor=executed_request(owner,binding,request_id='r',phase='ownership')
    assert owner_descriptor['backend_request']['query_parameters']['start']=='1793534340.12345678901234567890123456789'
    assert owner_descriptor['backend_request']['query_parameters']['end']==descriptor['backend_request']['query_parameters']['end']
    assert validate_request(owner_descriptor)
    descriptor['backend_request']['query_parameters']['end']='1793534400.123'
    with pytest.raises(ValueError):validate_request(descriptor)
    binding.update(capability='query_logs',mcp_path='/query_logs')
    rendered=render_query('query_logs',{'limit':1,'end':NOW},namespace='shop',deployment='api',pods=['api-a-b'],now=NOW)
    descriptor=executed_request(rendered,binding,request_id='r',phase='main',ownership_digest='c'*64)
    assert descriptor['limit']==descriptor['projection']['max_lines']==2
    assert descriptor['backend_request']['query_parameters']['end']=='1793534400123456789'
    assert validate_request(descriptor)
    owner=render_query('ownership',{'start':rendered.start,'end':rendered.end},namespace='shop',deployment='api',now=NOW)
    binding.update(capability='query_metrics',mcp_path='/query_metrics')
    owner_descriptor=executed_request(owner,binding,request_id='r',phase='ownership')
    assert owner_descriptor['backend_request']['query_parameters']['end']=='1793534400.123456789'
    assert owner_descriptor['backend_request']['query_parameters']['start']=='1793534340.123456789'
    assert validate_request(owner_descriptor)
    binding.update(capability='query_logs',mcp_path='/query_logs')
    rendered=render_query('query_logs',{'end':exact},namespace='shop',deployment='api',pods=['api-a-b'],now=exact)
    with pytest.raises(ObservationReadError):executed_request(rendered,binding,request_id='r',phase='main',ownership_digest='c'*64)


@pytest.mark.parametrize('tool,clock,sample_end,boundary', [
    ('query_metrics', 1793578501.123456, '1793578501.123', None),
    ('query_metrics', 1793578501.999999, '1793578501.999', None),
    ('query_metrics', 1793578501.123456, '1793578501.123', 'before_start'),
    ('query_metrics', 1793578501.123456, '1793578501.123', 'after_end'),
    ('query_logs', 1793578501.916737, '1793578501.916', None),
    ('query_logs', 1793578501.999999, '1793578501.999', None),
    ('query_logs', 1793578501.916737, '1793578501.916', 'before_start'),
    ('query_logs', 1793578501.916737, '1793578501.916', 'after_end'),
])
def test_default_prom_window_with_millisecond_samples(tmp_path, monkeypatch, tool, clock, sample_end, boundary):
    import json
    from decimal import ROUND_HALF_UP, Decimal
    from urllib.parse import parse_qsl, urlsplit

    import test_observability_source_reader_contract as reader_contract
    from test_observability_source_record_chain import chain_state
    from tool_access_fixtures import rows

    from aiops.contracts.observability_source import (
        canonical_json,
        instant,
        parse,
        validate_request,
    )
    from apps.aiops_k8s_gateway.tool_access import ToolAccessError
    from apps.observability_source import BackendResponse

    f = chain_state(tmp_path, monkeypatch)
    f.state.now[0] = clock
    original_call = f.call
    facades = {'query_metrics': reader_contract.query_metrics, 'query_logs': reader_contract.query_logs}
    arguments = {'metric': 'pod_ready'} if tool == 'query_metrics' else {'window': '5m', 'limit': 1}
    f.call = lambda tool: {**original_call(tool), 'arguments': arguments}
    sent = []
    existing_facts = rows(f, 'tool_fact_payloads')

    async def facade_with_backend(args, runner=None, *, source=None):
        async def backend(request, remaining):
            expected = source.authorized
            parameters = dict(parse_qsl(urlsplit(request.url).query))
            assert parameters == expected['backend_request']['query_parameters']
            sent.append(expected)
            if expected['capability'] == 'query_logs':
                data = {'resultType': 'streams', 'result': [{'stream': {
                    'namespace': 'shop', 'pod': f.scope.workload_name + '-a-b', 'container': 'app',
                    'job': 'shop/' + f.scope.workload_name + '-a-b'},
                    'values': [[str(int(Decimal(sample_end) * 1_000_000_000)), 'fixture line']]}]}
                return BackendResponse(request, canonical_json({'status': 'success', 'data': data}),
                    source.route.peer, source.route.generation, source.route.backend_identity_digest, source.route.tenant)
            first, last = Decimal(sample_end) - (60 if expected['phase'] == 'ownership' else 3600), Decimal(sample_end)
            if tool == 'query_logs':
                end = instant(expected['end'])
                last = (Decimal(end.numerator) / end.denominator).quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)
                first = last - 60
            if expected['phase'] == 'ownership' and boundary:
                if boundary == 'before_start':
                    first -= Decimal('0.000001')
                else:
                    last += Decimal('0.000001')
            series = owner_rows() if expected['phase'] == 'ownership' else [
                {'metric': {'__name__': 'kube_pod_status_ready', 'job': 'kube-state-metrics',
                            'namespace': 'shop', 'pod': 'api-a-b'},
                 'first_value': [0, '1'], 'last_value': [0, '2']}]
            series = json.loads(json.dumps(series).replace('api', f.scope.workload_name))
            matrix = [{'metric': row['metric'], 'values': [
                [float(first), row['first_value'][1]], [float(last), row['last_value'][1]]]} for row in series]
            return BackendResponse(request, canonical_json({'status': 'success', 'data': {
                'resultType': 'matrix', 'result': matrix}}), source.route.peer,
                source.route.generation, source.route.backend_identity_digest, source.route.tenant)

        source.exchange = backend  # Only backend I/O varies; describe/execute/seal stay real.
        return await facades[source.authorized['capability']](args, runner=runner, source=source)

    monkeypatch.setattr(reader_contract, 'query_metrics', facade_with_backend)
    monkeypatch.setattr(reader_contract, 'query_logs', facade_with_backend)
    if boundary:
        with pytest.raises(ToolAccessError) as error:
            f.record_invoke(tool)
        assert (error.value.code, error.value.gap) == ('integration_unavailable', 'invalid_response')
        denial = next(row for row in rows(f, 'admin_audit') if row['action'] == 'observability_read_denied')
        assert json.loads(denial['after_json'])['diagnostic'] == {'stage': 'ownership_response_validation',
            'predicate': 'first_before_start' if boundary == 'before_start' else 'last_after_end',
            'field': 'first_value' if boundary == 'before_start' else 'last_value'}
        assert len(sent) == 1
        assert not rows(f, 'observability_read_ownership')
        assert rows(f, 'tool_fact_payloads') == existing_facts
        return

    result = f.record_invoke(tool)
    assert result['status'] == 'fetched' and result['fact']['gaps'] == []
    assert result['fact']['scope']['pod_count'] == 1
    if tool == 'query_metrics':
        assert result['fact']['data']['series'][0]['last'] == [float(sample_end), 2]
    else:
        assert result['fact']['data']['lines'] == [{'ts': sent[1]['end'],
            'pod': f.scope.workload_name + '-a-b', 'container': 'app', 'line': 'fixture line'}]
    owned = parse(bytes(rows(f, 'observability_read_ownership')[0]['canonical']))
    assert owned['pods'] == [f.scope.workload_name + '-a-b'] and owned['gaps'] == []
    records = [parse(bytes(row['canonical'])) for row in rows(f, 'observability_read_phase_records')]
    assert len(records) == len(sent) == len(rows(f, 'observability_read_phase_lookups')) == 2
    for record, expected in zip(records, sent):
        assert record['expected_request'] == expected == f.records[expected['phase']].request
        assert record['read_scope']['arguments'] == arguments
        assert validate_request(expected)
        duration = 60 if expected['phase'] == 'ownership' else (300 if tool == 'query_logs' else 3600)
        nanos = 1_000_000_000 if expected['capability'] == 'query_logs' else 1
        assert Decimal(expected['backend_request']['query_parameters']['end']) == Decimal(sample_end) * nanos
        assert Decimal(expected['backend_request']['query_parameters']['start']) == (Decimal(sample_end) - duration) * nanos
        assert expected['step_seconds'] == ('60' if nanos == 1 else None)
        spec = record['read_scope']['spec']
        assert instant(spec['window_end']) == instant(expected['end']) == Decimal(sample_end)
        assert spec['phase_windows'][expected['phase']] == [expected['start'], expected['end']]
    assert result['fact']['query']['end'] == sent[1]['end']
    saved = next(row for row in rows(f, 'tool_fact_payloads') if row['fact_id'] == result['fact']['fact_id'])
    assert json.loads(saved['payload_json']) == result['fact']
