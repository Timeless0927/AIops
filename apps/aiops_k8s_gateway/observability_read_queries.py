"""Observability Reads' pure bounded queries and sampled ownership checks."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, localcontext
import math
import re

from aiops.contracts.dsh import validate
from .resource_authorization import ResourceReadError


class ObservationReadError(ResourceReadError):
    def __init__(self, code, gap=None, *, diagnostic=None):
        super().__init__(code, "Observation could not be verified")
        self.gap = gap
        self.diagnostic = diagnostic


@dataclass(frozen=True)
class RenderedQuery:
    query: str
    start: str
    end: str
    step_seconds: int | None = None
    limit: int | None = None
    max_series: int | None = None


@dataclass(frozen=True)
class Ownership:
    pods: frozenset[str]
    reused: frozenset[str]
    gaps: tuple[str, ...] = ("owner_unresolved",)


@dataclass(frozen=True)
class Gap:
    reason: str


_METRICS = {
    "pod_ready": ("kube_pod_status_ready", "max", 'condition="true"', "0/1"),
    "pod_restarts": ("kube_pod_container_status_restarts_total", "increase", "", "次/5m"),
    "container_waiting": ("kube_pod_container_status_waiting_reason", "container", "", "0/1"),
    "container_last_terminated": ("kube_pod_container_status_last_terminated_reason", "container", "", "0/1"),
    "deployment_available_replicas": ("kube_deployment_status_replicas_available", "deployment", "", "个"),
    "http_request_rate": ("http_requests_total", "rate", "", "req/s"),
    "http_5xx_rate": ("http_requests_total", "rate", 'status=~"5.."', "req/s"),
    "http_latency_p95": ("http_request_duration_seconds_bucket", "histogram", "", "s"),
}
_DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?"
_DNS = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*\Z")


def _name(value, maximum=253, *, field=None, stage="query_render"):
    if not isinstance(value, str) or not 1 <= len(value) <= maximum or not _DNS.fullmatch(value):
        raise ObservationReadError("invalid_request", diagnostic=
            {'stage': stage, 'predicate': "invalid_name", 'field': field})
    return value


def _quote(value):
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _instant(value):
    """Preserve every fractional digit and normalize offsets without float."""
    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        raise ValueError("Invalid instant")
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})", value)
    if match is None:
        raise ValueError("Invalid instant")
    base, fraction, offset = match.groups()
    if offset != "Z" and (int(offset[1:3]) > 23 or int(offset[4:]) > 59):
        raise ValueError("Invalid offset")
    moment = datetime.fromisoformat(base + ("+00:00" if offset == "Z" else offset))
    delta = moment.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    with localcontext() as context:
        context.prec = max(80, len(fraction or "") + 20)
        return Decimal(delta.days * 86400 + delta.seconds) + Decimal(fraction or "0")


def _timestamp(value):
    seconds = int(value // 1)
    fraction = value - seconds
    base = datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return base + (format(fraction, "f")[1:].rstrip("0") if fraction else "") + "Z"


def _decimal(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("Expected exact decimal")
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError("Expected finite decimal")
    return result


def render_query(tool, arguments, *, namespace, deployment, pods=(), now):
    """Fixed queries; now is an explicit RFC3339 clock reading.

    ownership accepts only Gateway-derived start/end, never model input.
    Pass Ownership as pods to enforce reuse and indistinguishable pod denial.
    """
    _name(namespace, 63, field="namespace")
    _name(deployment, field="deployment")
    try:
        with localcontext() as context:
            context.prec = 80
            return _render(tool, arguments, namespace, deployment, pods, now)
    except ObservationReadError:
        raise
    except (ValueError, TypeError, KeyError, InvalidOperation, OverflowError):
        raise ObservationReadError("invalid_request", diagnostic=
            {'stage': "query_render", 'predicate': "value_rejected", 'field': None}) from None


def _render(tool, arguments, namespace, deployment, pods, now):
    current = _instant(now)
    if tool == "ownership":
        if not isinstance(arguments, dict) or set(arguments) != {"start", "end"}:
            raise ObservationReadError("invalid_request", diagnostic=
                {'stage': "query_render", 'predicate': "invalid_ownership_window", 'field': None})
        start, end = _instant(arguments["start"]), _instant(arguments["end"])
        if not 0 < end - start <= 21600 or not current - 604800 <= end <= current:
            raise ObservationReadError("invalid_request", diagnostic=
                {'stage': "query_render", 'predicate': "invalid_ownership_window", 'field': None})
        query = _ownership_query(namespace, deployment, int(end - start) + 300)
        return _bounded(RenderedQuery(query, _timestamp(end - 60), _timestamp(end), 60, max_series=200), 16384)
    schema = {"query_metrics": "DshQueryMetricsInput", "query_logs": "DshQueryLogsInput"}[tool]
    try:
        validate(schema, arguments)
    except (ValueError, TypeError, KeyError, InvalidOperation, OverflowError):
        raise ObservationReadError("invalid_request", diagnostic=
            {'stage': "input_dto", 'predicate': "arguments_rejected", 'field': None}) from None
    args = dict(arguments)
    end = _instant(args.get("end", now))
    if "end" not in args:
        # Both tools use Prometheus ownership; select precision before freezing the window.
        end = end.quantize(Decimal("0.001"), rounding=ROUND_FLOOR)
    if not current - 604800 <= end <= current:
        raise ObservationReadError("invalid_request", diagnostic=
            {'stage': "query_render", 'predicate': "end_out_of_range", 'field': "end"})
    window = args.get("window", "1h" if tool == "query_metrics" else "15m")
    duration = int(window[:-1]) * (60 if window.endswith("m") else 3600)
    start = end - duration
    ownership = pods if isinstance(pods, Ownership) else None
    names = sorted(ownership.pods - ownership.reused if ownership else set(pods))
    if len(names) > 50:
        raise ObservationReadError("scope_unverifiable", "too_many_objects", diagnostic=
            {'stage': "query_render", 'predicate': "too_many_pods", 'field': "pod"})
    for name in names:
        _name(name, field="pod")
    selected = args.get("pod_name")
    if selected is not None and (selected not in names or (ownership and selected in ownership.reused)):
        raise ObservationReadError("scope_unverifiable", "pod_not_in_scope", diagnostic=
            {'stage': "query_render", 'predicate': "pod_not_in_scope", 'field': "pod_name"})
    if not names:
        raise ObservationReadError("scope_unverifiable", "owner_unresolved", diagnostic=
            {'stage': "query_render", 'predicate': "owner_unresolved", 'field': "pod"})
    pod_match = ('pod=' + _quote(selected) if selected else
                 'pod=~' + _quote("|".join(re.escape(name) for name in names)))
    if tool == "query_logs":
        query = '{namespace=' + _quote(namespace) + ', ' + pod_match
        if "container" in args:
            query += ', container=' + _quote(args["container"])
        query += '}'
        for field, operator in (("contains", "|="), ("exclude", "!=")):
            for literal in args.get(field, []):
                query += ' ' + operator + ' ' + _quote(literal)
        if args.get("errors_only", False):
            query += ' |~ "(?i)(error|exception|fatal|panic)"'
        return _bounded(RenderedQuery(query, _timestamp(start), _timestamp(end), limit=args.get("limit", 20) + 1), 8192)
    metric, operation, extra, _ = _METRICS[args["metric"]]
    job = "annotated-pods" if operation in {"rate", "histogram"} else "kube-state-metrics"
    selector = 'job=' + _quote(job) + ',namespace=' + _quote(namespace)
    selector += ',deployment=' + _quote(deployment) if operation == "deployment" else ',' + pod_match
    selector += ',' + extra if extra else ''
    source = metric + '{' + selector + '}'
    keys = "job,namespace,deployment" if operation == "deployment" else "job,namespace,pod"
    if operation == "container":
        keys += ",container,reason"
    if operation in {"increase", "rate", "histogram"}:
        source = ("increase" if operation == "increase" else "rate") + '(' + source + '[5m])'
        expression = 'sum by (' + keys + (',le' if operation == "histogram" else '') + ') (' + source + ')'
    else:
        expression = 'max by (' + keys + ') (' + source + ')'
    if operation == "histogram":
        expression = 'histogram_quantile(0.95, ' + expression + ')'
    query = 'label_replace(' + expression + ', "__name__", ' + _quote(metric) + ', "", "")'
    return _bounded(RenderedQuery(query, _timestamp(start), _timestamp(end), max(15, duration // 60), max_series=30), 16384)


def _bounded(rendered, limit):
    if len(rendered.query.encode("utf-8")) > limit:
        raise ObservationReadError("query_too_large", diagnostic=
            {'stage': "query_render", 'predicate': "query_too_large", 'field': None})
    return rendered


def _ownership_query(namespace, deployment, seconds):
    common = 'job="kube-state-metrics",namespace=' + _quote(namespace)
    rs = re.escape(deployment) + '-[a-z0-9]+'
    pod = rs + '-[a-z0-9]+'
    specs = (
        ("rs_owner", "kube_replicaset_owner", "job namespace replicaset owner_kind owner_name owner_is_controller", ',owner_kind="Deployment",owner_name=' + _quote(deployment) + ',owner_is_controller="true"', "max"),
        ("pod_owner", "kube_pod_owner", "job namespace pod owner_kind owner_name owner_is_controller", ',owner_kind="ReplicaSet",owner_name=~' + _quote(rs) + ',owner_is_controller="true"', "max"),
        ("pod_uid", "kube_pod_info", "job namespace pod uid", ',pod=~' + _quote(pod), "max"),
        *(("rs_created_" + op, "kube_replicaset_created", "job namespace replicaset", ',replicaset=~' + _quote(rs), op) for op in ("min", "max")),
        *(("dep_created_" + op, "kube_deployment_created", "job namespace deployment", ',deployment=' + _quote(deployment), op) for op in ("min", "max")),
    )
    parts = []
    for part, metric, keys, match, operation in specs:
        selector = metric + '{' + ('job="kube-state-metrics"' if metric == "up" else common) + match + '}'
        if operation != "now":
            aggregation = {"up_min": "min", "up_count": "count"}.get(operation, operation)
            selector = aggregation + '_over_time(' + selector + '[' + str(seconds) + 's])'
        aggregate = 'min' if operation in {"min", "up_min"} else 'max'
        expression = aggregate + ' by (' + keys.replace(' ', ',') + ') (' + selector + ')'
        parts.append('label_replace(' + expression + ', "aiops_part", ' + _quote(part) + ', "", "")')
    return ' or '.join(parts)


_OWNER_KEYS = {
    "rs_owner": "job namespace replicaset owner_kind owner_name owner_is_controller",
    "pod_owner": "job namespace pod owner_kind owner_name owner_is_controller",
    "pod_uid": "job namespace pod uid",
    "rs_created_min": "job namespace replicaset",
    "rs_created_max": "job namespace replicaset",
    "dep_created_min": "job namespace deployment",
    "dep_created_max": "job namespace deployment",
}


def ownership_snapshot(rows, *, namespace, deployment, anchor_created, start, end):
    """Confirm a bounded authorized subset; never assert historical completeness."""
    try:
        _name(namespace, 63, stage="ownership_check")
        _name(deployment, stage="ownership_check")
        with localcontext() as context:
            context.prec = 80
            return _ownership(rows, namespace, deployment, anchor_created,
                              _instant(start), _instant(end))
    except ObservationReadError:
        raise
    except (ValueError, TypeError, KeyError, InvalidOperation, OverflowError, AttributeError):
        return Gap("owner_snapshot_invalid")


def _ownership(rows, namespace, deployment, anchor_created, start, end):
    if not 0 < end - start <= 21600:
        raise ValueError("Invalid window")
    if not isinstance(rows, list) or len(rows) > 200:
        raise ObservationReadError("integration_unavailable", "invalid_response", diagnostic=
            {'stage': "ownership_check", 'predicate': "invalid_series", 'field': "series"})
    groups = {part: [] for part in _OWNER_KEYS}
    seen = set()
    inexact_creation = False
    for row in rows:
        labels = row["metric"]
        if isinstance(labels, dict) and len(labels) > 16:
            raise ObservationReadError("integration_unavailable", "invalid_response", diagnostic=
                {'stage': "ownership_check", 'predicate': "invalid_labels", 'field': "metric"})
        if (not isinstance(labels, dict)
                or any(not isinstance(key, str) or not isinstance(value, str)
                       or not 1 <= len(value) <= 256 for key, value in labels.items())):
            raise ValueError("Invalid labels")
        part = labels["aiops_part"]
        if part not in _OWNER_KEYS or set(labels) != set(_OWNER_KEYS[part].split()) | {"aiops_part"}:
            raise ValueError("Wrong labels")
        if labels["job"] != "kube-state-metrics" or (
                "namespace" in labels and labels["namespace"] != namespace):
            raise ValueError("Wrong scope")
        if "owner_is_controller" in labels and labels["owner_is_controller"] != "true":
            raise ValueError("Not a controller")
        if "owner_kind" in labels and labels["owner_kind"] != (
                "Deployment" if part == "rs_owner" else "ReplicaSet"):
            raise ValueError("Wrong controller kind")
        for key in ("pod", "replicaset", "deployment", "owner_name"):
            if key in labels:
                _name(labels[key], stage="ownership_check")
        if "deployment" in labels and labels["deployment"] != deployment:
            raise ValueError("Wrong Deployment")
        identity = tuple(sorted(labels.items()))
        if identity in seen:
            raise ValueError("Duplicate series")
        seen.add(identity)
        count = row["sample_count"]
        first, last = row["first_value"], row["last_value"]
        if type(count) is not int or count not in (1, 2):
            raise ValueError("Invalid sample count")
        values = []
        for point in (first, last):
            if not isinstance(point, (list, tuple)) or len(point) != 2:
                raise ValueError("Invalid point")
            timestamp = _sample_number(point[0])
            value = _sample_number(point[1])
            if part.startswith("dep_created") and isinstance(point[1], float):
                inexact_creation = True
            if not end - 60 <= timestamp <= end or value < 0:
                raise ValueError("Invalid sample")
            values.append((timestamp, value))
        if values[0][0] > values[1][0] or (count == 1 and values[0] != values[1]):
            raise ValueError("Invalid sample order")
        if count == 2 and values[0][0] == values[1][0]:
            raise ValueError("Duplicate point")
        if values[1][0] != end:
            continue
        value = values[1][1]
        if part in {"rs_owner", "pod_owner", "pod_uid"} and value != 1:
            raise ValueError("Invalid identity indicator")
        groups[part].append((labels, value))

    if inexact_creation:
        return Gap("deployment_identity_unverified")

    # Deployment identity is checked before completeness or empty-set claims.
    try:
        anchor = _instant(anchor_created)
    except (ValueError, TypeError):
        return Gap("deployment_identity_unverified")
    low, high = groups["dep_created_min"], groups["dep_created_max"]
    if not low or not high:
        return Gap("deployment_identity_unverified")
    if len(low) != 1 or len(high) != 1:
        return Gap("owner_snapshot_invalid")
    creation = [low[0][1], high[0][1]]
    if creation[0] != creation[1]:
        return Gap("deployment_recreated")
    if anchor != creation[0]:
        if anchor % 1 and creation[0] % 1 == 0 and int(anchor) == creation[0]:
            return Gap("deployment_identity_unverified")
        return Gap("deployment_recreated")

    rs_controllers = {}
    for labels, _ in groups["rs_owner"]:
        rs = labels["replicaset"]
        if rs in rs_controllers:
            return Gap("owner_snapshot_invalid")
        rs_controllers[rs] = labels["owner_name"]
    replicasets = {labels["replicaset"] for labels, _ in groups["rs_owner"]
                   if labels["owner_name"] == deployment}
    controllers = {}
    for labels, _ in groups["pod_owner"]:
        pod = labels["pod"]
        if pod in controllers:
            return Gap("owner_snapshot_invalid")
        controllers[pod] = labels["owner_name"]
    pods = {pod for pod, owner in controllers.items() if owner in replicasets}
    if len(pods) > 50:
        return Gap("too_many_objects")

    def indexed(part, key):
        return {labels[key]: value for labels, value in groups[part]}

    minimum = indexed("rs_created_min", "replicaset")
    maximum = indexed("rs_created_max", "replicaset")
    uids = {}
    for labels, _ in groups["pod_uid"]:
        uids.setdefault(labels["pod"], set()).add(labels["uid"])
    known_rs = {rs for rs in replicasets if rs in minimum and rs in maximum and minimum[rs] == maximum[rs]}
    reused_rs = {rs for rs in replicasets if rs in minimum and rs in maximum and minimum[rs] != maximum[rs]}
    reused = {pod for pod in pods if len(uids.get(pod,())) > 1 or controllers[pod] in reused_rs}
    confirmed = {pod for pod in pods if len(uids.get(pod,())) == 1 and controllers[pod] in known_rs} - reused
    # Only returned Pod candidates matter: absence of unobserved historical
    # objects is not a gap. A proven other Deployment is explicitly out of scope;
    # a missing controller link remains unresolved, even alongside safe Pods.
    excluded = {pod for pod, rs in controllers.items()
                if rs in rs_controllers and rs_controllers[rs] != deployment}
    candidates = (set(controllers) | set(uids)) - excluded
    unresolved = not confirmed or bool(candidates - confirmed)
    gaps = ('name_reused','owner_unresolved') if reused else (('owner_unresolved',) if unresolved else ())
    return Ownership(frozenset(confirmed),frozenset(reused),gaps)


def _sample_number(value):
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Invalid sample")
        return Decimal(str(value))
    return _decimal(value)


def executed_request(rendered, binding, *, request_id, phase, ownership_digest=None):
    """Gateway expected descriptor, independent of the future transport serializer."""
    import hashlib
    logs = binding['capability'] == 'query_logs'
    times = {}
    for key in ('start', 'end'):
        value = _instant(getattr(rendered, key))
        if logs:
            with localcontext() as context:
                context.prec = 160
                nanos = value * 1_000_000_000
                if nanos != nanos.to_integral_value():
                    raise ObservationReadError('invalid_request')
                times[key] = str(int(nanos))
        else:
            times[key] = format(value, 'f')
    step = None if logs else str(rendered.step_seconds)
    limit = rendered.limit if logs else None
    parameters = {'query':rendered.query, **times}
    parameters.update({'limit':str(limit),'direction':'backward'} if logs else {'step':step})
    headers = {'accept':'application/json'}
    if binding['tenant'] is not None: headers['x-scope-orgid'] = binding['tenant']
    return dict(request_spec_version=2, request_id=request_id, phase=phase,
        **{k:binding[k] for k in ('capability','capability_version','mcp_method','mcp_path',
                                  'source_generation','backend_identity_digest','target_digest','tenant')},
        backend_request=dict(method='GET', path='/loki/api/v1/query_range' if logs else '/api/v1/query_range',
            query_parameters=parameters, body_sha256=hashlib.sha256(b'').hexdigest(), result_headers=headers),
        query_text=rendered.query, start=rendered.start, end=rendered.end, step_seconds=step, limit=limit,
        direction='backward' if logs else None, mode='raw_page' if logs else 'raw',
        projection=dict(max_series=None if logs else rendered.max_series, max_lines=limit,
                        sample_size=None if logs else 2, cursor=None, max_bytes=65536),
        ownership_digest=ownership_digest)


# Keep the public values' established import and pickle identity.
ObservationReadError.__module__ = __package__ + ".observability_reads"
RenderedQuery.__module__ = __package__ + ".observability_reads"
Ownership.__module__ = __package__ + ".observability_reads"
Gap.__module__ = __package__ + ".observability_reads"
render_query.__module__ = __package__ + ".observability_reads"
ownership_snapshot.__module__ = __package__ + ".observability_reads"
