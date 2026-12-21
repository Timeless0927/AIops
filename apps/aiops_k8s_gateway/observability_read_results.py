"""Observability Reads internal facade validation and bounded projections.

Pure response processing: all rows are checked before projection/truncation.
No client, credentials, source admission, authorization, clock or persistence.
"""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
import json
import math
import re

from .chat_content_safety import contains_sensitive, redact


class ResponseRejected(ValueError):
    def __init__(self, code="integration_unavailable", gap="invalid_response", count=0, *, window=None,
                 predicate="value_rejected", field=None):
        super().__init__("Observation response rejected")
        self.code, self.gap, self.count = code, gap, count
        self.window = window
        self.diagnostic = {'stage': "response_validation", 'predicate': predicate, 'field': field}


def facade_data(raw, tool, request_id):
    if raw.get("tool_name") != tool:
        raise ResponseRejected(predicate="tool_mismatch", field="tool_name")
    if raw.get("request_id") != request_id:
        raise ResponseRejected(predicate="request_mismatch", field="request_id")
    if raw.get("status") not in {"succeeded", "partial"}:
        raise ResponseRejected(predicate="invalid_status", field="status")
    if raw.get("errors") not in ([], ()):
        raise ResponseRejected(predicate="errors_present", field="errors")
    if type(raw.get("truncated")) is not bool:
        raise ResponseRejected(predicate="invalid_truncated", field="truncated")
    if not isinstance(raw.get("data"), dict):
        raise ResponseRejected(predicate="invalid_data", field="data")
    return raw["data"], raw["truncated"]


def _count(value, field):
    if type(value) is not int or value < 0:
        raise ResponseRejected(predicate="invalid_count", field=field)
    return value


def _number(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ResponseRejected(predicate="invalid_number", field=field)
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise ValueError()
        return result
    except (ValueError, InvalidOperation):
        raise ResponseRejected(predicate="invalid_number", field=field) from None


def _time(value, field=None):
    if not isinstance(value, str) or len(value) > 64:
        raise ResponseRejected(predicate="invalid_timestamp", field=field)
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})", value)
    if not match:
        raise ResponseRejected(predicate="invalid_timestamp", field=field)
    base, fraction, offset = match.groups()
    if offset != "Z" and (int(offset[1:3]) > 23 or int(offset[4:]) > 59):
        raise ResponseRejected(predicate="invalid_timestamp", field=field)
    try:
        moment = datetime.fromisoformat(base + ("+00:00" if offset == "Z" else offset))
        delta = moment.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
        with localcontext() as context:
            context.prec = 80
            return Decimal(delta.days * 86400 + delta.seconds) + Decimal(fraction or "0")
    except (ValueError, OverflowError):
        raise ResponseRejected(predicate="invalid_timestamp", field=field) from None


def _log_timestamp(value):
    # Loki's raw facade preserves backend nanoseconds as decimal strings.
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        nanos = int(value)
        seconds, remainder = divmod(nanos, 1_000_000_000)
        try:
            base = datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        except (ValueError, OverflowError, OSError):
            raise ResponseRejected(predicate="invalid_timestamp", field="ts") from None
        text = base + (f".{remainder:09d}".rstrip("0") if remainder else "") + "Z"
        return _time(text, "ts"), text
    return _time(value, "ts"), value


def _labels(value, field):
    if (not isinstance(value, dict) or len(value) > 16
            or any(not isinstance(key, str) or not isinstance(text, str)
                   or not 1 <= len(key.encode()) <= 256 or len(text.encode()) > 4096
                   for key, text in value.items())):
        raise ResponseRejected(predicate="invalid_labels", field=field)
    return value


def _point(value, timestamp_predicate, field):
    if not isinstance(value, list) or len(value) != 2:
        raise ResponseRejected(predicate="invalid_point", field=field)
    try:
        timestamp = _number(value[0], field)
    except ResponseRejected:
        raise ResponseRejected(window={"predicate": timestamp_predicate},
                               predicate=timestamp_predicate, field=field) from None
    return timestamp, _number(value[1], field)


def _sample(row, start, end, maximum, series_index):
    if not isinstance(row, dict):
        raise ResponseRejected(predicate="invalid_series_row", field="series")
    labels = _labels(row.get("metric"), "metric")
    count = _count(row.get("sample_count"), "sample_count")
    if not 1 <= count <= maximum:
        raise ResponseRejected(predicate="sample_count_out_of_range", field="sample_count")
    try:
        first = _point(row.get("first_value"), "invalid_first_timestamp", "first_value")
        last = _point(row.get("last_value"), "invalid_last_timestamp", "last_value")
        predicate = ("first_before_start" if start > first[0] else
                     "first_after_last" if first[0] > last[0] else
                     "last_after_end" if last[0] > end else None)
        if predicate:
            raise ResponseRejected(window={"predicate": predicate}, predicate=predicate,
                                   field="last_value" if predicate == "last_after_end" else "first_value")
    except ResponseRejected as exc:
        if exc.window is not None:
            exc.window.update(series_index=series_index, validation_start=str(start), validation_end=str(end))
        raise
    if (count == 1 and first != last) or (count > 1 and first[0] == last[0]):
        raise ResponseRejected(predicate="sample_count_mismatch", field="sample_count")
    return labels, count, first, last


def window_diagnostic(rejection, wire, request, call_id):
    """Read only the first refusal's times from the already verified phase bytes.

    Diagnostic extraction is best effort; it never changes the rejection. The
    caller retains read_result authentication/canonical checks and audit failure
    handling. No raw text, sample value or label enters the returned object.
    """
    if rejection is None:
        return None
    try:
        def timestamp(value):
            text = str(value) if type(value) in (int, Decimal) else value
            if (type(text) is not str or len(text) > 128 or
                    re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", text) is None):
                return None
            try:
                return text if Decimal(text).is_finite() else None
            except InvalidOperation:
                return None

        data = json.loads(wire, parse_float=Decimal)
        row = data['data']['series'][rejection['series_index']]
        diagnostic = dict(version=1, stage='response_validation', phase=request['phase'],
            call_id=call_id, **rejection, request_start=request['start'], request_end=request['end'],
            unit='unix_seconds', encoding='decimal',
            sample_first=timestamp(row['first_value'][0]), sample_last=timestamp(row['last_value'][0]))
        from aiops.contracts.observability_source import digest
        diagnostic['expected_request_digest'] = digest(request)
        if len(json.dumps(diagnostic, ensure_ascii=False).encode('utf-8')) <= 2048:
            return diagnostic
    except (ArithmeticError, IndexError, KeyError, RecursionError, TypeError, ValueError):
        # Invalid/oversized diagnostic data must not replace the original denial.
        return None
    return None


def owner_rows(payload, *, end):
    data, truncated = payload
    rows = data.get("series")
    if not isinstance(rows, list) or len(rows) > 200:
        raise ResponseRejected(predicate="invalid_series", field="series")
    returned, total = _count(data.get("returned_series"), "returned_series"), _count(data.get("series_count"), "series_count")
    if returned != len(rows) or total < returned:
        raise ResponseRejected(predicate="series_count_mismatch", field=None)
    if total > returned or truncated:
        raise ResponseRejected("scope_unverifiable", "too_many_objects", predicate="ownership_truncated", field=None)
    endpoint = _time(end, "end")
    for index, row in enumerate(rows):
        labels, _, _, _ = _sample(row, endpoint - 60, endpoint, 2, index)
        if labels.get("aiops_part", "").startswith("dep_created") and any(
                isinstance(row[key][1], float) for key in ("first_value", "last_value")):
            raise ResponseRejected("scope_unverifiable", "deployment_identity_unverified",
                                   predicate="inexact_creation", field=None)
    return rows


_METRIC_RULES = {
    "pod_ready": ("kube_pod_status_ready", "kube-state-metrics", "0/1", "pod"),
    "pod_restarts": ("kube_pod_container_status_restarts_total", "kube-state-metrics", "次/5m", "pod"),
    "container_waiting": ("kube_pod_container_status_waiting_reason", "kube-state-metrics", "0/1", "pod container reason"),
    "container_last_terminated": ("kube_pod_container_status_last_terminated_reason", "kube-state-metrics", "0/1", "pod container reason"),
    "deployment_available_replicas": ("kube_deployment_status_replicas_available", "kube-state-metrics", "个", "deployment"),
    "http_request_rate": ("http_requests_total", "annotated-pods", "req/s", "pod"),
    "http_5xx_rate": ("http_requests_total", "annotated-pods", "req/s", "pod"),
    "http_latency_p95": ("http_request_duration_seconds_bucket", "annotated-pods", "s", "pod"),
}


def project_metrics(payload, metric, namespace, deployment, pods, start, end, step):
    data, truncated = payload
    rows = data.get("series")
    if not isinstance(rows, list) or len(rows) > 30:
        raise ResponseRejected(predicate="invalid_series", field="series")
    returned, total = _count(data.get("returned_series"), "returned_series"), _count(data.get("series_count"), "series_count")
    if returned != len(rows) or total < returned or truncated != (total > returned):
        raise ResponseRejected(predicate="series_count_mismatch", field=None)
    name, job, unit, keys = _METRIC_RULES[metric]
    fields, violations, output = set(keys.split()), 0, []
    beginning, ending = _time(start, "start"), _time(end, "end")
    seen = set()
    for index, row in enumerate(rows):
        labels, count, first, last = _sample(row, beginning, ending, int((ending - beginning) // step) + 1, index)
        wrong = (set(labels) != fields | {"__name__", "job", "namespace"}
                 or labels.get("__name__") != name or labels.get("job") != job
                 or labels.get("namespace") != namespace
                 or (labels.get("deployment") != deployment if "deployment" in fields
                     else labels.get("pod") not in pods))
        violations += int(wrong)
        identity = tuple(sorted(labels.items()))
        if identity in seen:
            raise ResponseRejected(predicate="duplicate_series", field="metric")
        seen.add(identity)
        projected = {key: redact(labels[key]) for key in fields if key in labels}
        if "reason" in projected and contains_sensitive(projected["reason"]):
            projected["reason"] = "[REDACTED]"
        points = [[float(value) for value in point] for point in (first, last)]
        if any(not math.isfinite(value) for point in points for value in point):
            raise ResponseRejected(predicate="nonfinite_projection", field=None)
        output.append({**projected, "first": points[0], "last": points[1], "sample_count": count})
    if violations:
        raise ResponseRejected("scope_unverifiable", "result_out_of_scope", violations,
                               predicate="metric_scope_mismatch", field="metric")
    return {"metric": metric, "unit": unit, "window": {"start": start, "end": end, "step_seconds": step},
            "series": output, "series_count": total, "omitted_series": total - returned}, []


def project_logs(payload, namespace, pods, arguments, start, end):
    data, truncated_backend = payload
    rows = data.get("raw_lines")
    limit = arguments.get("limit", 20)
    if rows is None and truncated_backend:
        raise ResponseRejected("integration_unavailable", "output_truncated", predicate="missing_raw_page", field="raw_lines")
    if not isinstance(rows, list) or len(rows) > limit + 1 or data.get("mode") != "raw_page":
        raise ResponseRejected(predicate="invalid_raw_page", field=None)
    returned, total = _count(data.get("returned_lines"), "returned_lines"), _count(data.get("total_matched"), "total_matched")
    if (returned != len(rows) or total < returned
            or type(data.get("line_count")) is not int or data["line_count"] != returned):
        raise ResponseRejected(predicate="line_count_mismatch", field=None)
    if total > returned and not truncated_backend:
        raise ResponseRejected(predicate="truncated_mismatch", field="truncated")
    beginning, ending = _time(start, "start"), _time(end, "end")
    violations, checked = 0, []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("line"), str):
            raise ResponseRejected(predicate="invalid_line", field="line")
        labels = _labels(row.get("labels"), "labels")
        pod, container = labels.get("pod"), labels.get("container")
        violations += int(labels.get("namespace") != namespace or pod not in pods
                          or labels.get("job") != f"{namespace}/{pod}"
                          or ("container" in arguments and container != arguments["container"]))
        if not isinstance(container, str) or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", container):
            raise ResponseRejected(predicate="invalid_container", field="container")
        instant, timestamp = _log_timestamp(row.get("ts"))
        if not beginning <= instant <= ending:
            raise ResponseRejected(predicate="timestamp_out_of_range", field="ts")
        checked.append((instant, timestamp, pod, container, row["line"]))
    if violations:
        raise ResponseRejected("scope_unverifiable", "result_out_of_scope", violations,
                               predicate="log_scope_mismatch", field="labels")
    checked.sort(key=lambda item: item[0], reverse=True)
    lines, redacted, truncated = [], 0, 0
    for _, timestamp, pod, container, original in checked[:limit]:
        line = "[REDACTED]" if contains_sensitive(original) else redact(original)
        redacted += int(line != original)
        if len(line.encode()) > 1024:
            line = line.encode()[:1024].decode("utf-8", errors="ignore")
            truncated += 1
        lines.append({"ts": timestamp, "pod": redact(pod), "container": redact(container), "line": line})
    extra = returned > limit
    gaps = ["logs_truncated"] if extra or truncated_backend or truncated else []
    return {"window": {"start": start, "end": end}, "lines": lines, "effective_limit": limit,
            "returned_by_backend": returned, "limit_reached": extra, "backend_truncated": truncated_backend,
            "omitted_lines": 0, "truncated_lines": truncated, "redacted_lines": redacted}, gaps
