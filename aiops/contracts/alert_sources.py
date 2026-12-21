"""Alert source DTOs and Alertmanager canonicalization; no I/O or authority."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

MAX_BODY_BYTES = 262144
MAX_ALERTS = 100
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)\Z")


class AlertSourceError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def text(value, field, limit=253, *, nullable=False):
    if nullable and value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
        raise AlertSourceError("invalid_request", f"Invalid {field}")
    return value.strip()


def identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise AlertSourceError("invalid_request", "Invalid identifier")
    return value


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def utc(value, *, nullable=False):
    if nullable and value is None:
        return None
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        raise AlertSourceError("invalid_request", "Timestamp requires timezone and at most microsecond precision")
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise AlertSourceError("invalid_request", "Invalid timestamp") from None
    if not 1970 <= at.year <= 9998:
        raise AlertSourceError("invalid_request", "Timestamp outside supported range")
    return at.isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class NormalizedSignal:
    fingerprint: str
    alertname: str
    status: str
    severity: str
    cluster_id: str
    namespace: str
    summary: str
    workload_kind: str | None
    workload_name: str | None
    service_hint: str | None
    started_at: str
    ends_at: str | None

    def document(self):
        return asdict(self)


def normalize_payload(body: bytes) -> tuple[NormalizedSignal, ...]:
    if type(body) is not bytes or not 0 < len(body) <= MAX_BODY_BYTES:
        raise AlertSourceError("invalid_request", "Invalid body size")
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise AlertSourceError("invalid_request", "Invalid JSON") from None
    alerts = payload.get("alerts") if isinstance(payload, dict) else None
    if not isinstance(alerts, list) or not 1 <= len(alerts) <= MAX_ALERTS:
        raise AlertSourceError("invalid_request", "Invalid alerts batch")
    result = []
    for raw in alerts:
        if not isinstance(raw, dict) or not isinstance(raw.get("labels"), dict):
            raise AlertSourceError("invalid_request", "Invalid alert")
        labels = raw["labels"]
        annotations = raw.get("annotations", {})
        if not isinstance(annotations, dict):
            raise AlertSourceError("invalid_request", "Invalid annotations")
        status = raw.get("status")
        if not isinstance(status, str) or status not in {"firing", "resolved"}:
            raise AlertSourceError("invalid_request", "Invalid alert status")
        start = utc(raw.get("startsAt"))
        # Alertmanager's year-one endsAt denotes an open firing alert, never a recovery.
        end_value = raw.get("endsAt")
        if status == "firing" and end_value == "0001-01-01T00:00:00Z":
            end_value = None
        end = utc(end_value, nullable=status == "firing")
        if end is not None and end < start:
            raise AlertSourceError("invalid_request", "endsAt precedes startsAt")
        kind, name = None, None
        for k, keys in (("Deployment", ("deployment", "deployment_name")),
                        ("StatefulSet", ("statefulset", "statefulset_name")),
                        ("DaemonSet", ("daemonset", "daemonset_name")),
                        ("CronJob", ("cronjob", "cronjob_name")), ("Job", ("job_name",))):
            name = next((labels[key] for key in keys if labels.get(key)), None)
            if name:
                kind = k
                break
        name = name or annotations.get("workload_name") or labels.get("app.kubernetes.io/name") or labels.get("app")
        hint = next((labels[key] for key in ("service", "service_name", "app.kubernetes.io/name", "app") if labels.get(key)), None)
        severity = text(labels.get("severity", "info"), "severity", 30).lower()
        severity = {"error": "high", "warning": "medium", "info": "low"}.get(severity, severity)
        if severity not in {"critical", "high", "medium", "low"}:
            severity = "low"
        summary = annotations.get("description") or annotations.get("summary") or ""
        if summary != "":
            summary = text(summary, "summary", 2000)
        result.append(NormalizedSignal(
            text(raw.get("fingerprint"), "fingerprint", 256), text(labels.get("alertname"), "alertname", 200),
            "recovered" if status == "resolved" else "firing", severity,
            text(labels.get("cluster"), "cluster", 200), text(labels.get("namespace"), "namespace"),
            summary, kind, text(name, "workload_name", nullable=True), text(hint, "service_hint", nullable=True), start, end,
        ))
    return tuple(result)


def normalized_digest(signals):
    if not isinstance(signals, tuple) or any(type(s) is not NormalizedSignal for s in signals):
        raise AlertSourceError("invalid_request", "Expected normalized signals")
    return digest([s.document() for s in signals])


def configuration(value):
    fields = {"adapter", "enabled", "auth_mode", "credential_ref", "allowed_cluster_ids", "allowed_target_ids"}
    if not isinstance(value, dict) or set(value) != fields:
        raise AlertSourceError("invalid_request", "Invalid source configuration fields")
    if (value["adapter"] != "alertmanager" or type(value["enabled"]) is not bool
            or not isinstance(value["auth_mode"], str) or value["auth_mode"] not in {"bearer", "hmac"}):
        raise AlertSourceError("invalid_request", "Invalid adapter, mode or enablement")
    result = {**value, "credential_ref": identifier(value["credential_ref"])}
    for field in ("allowed_cluster_ids", "allowed_target_ids"):
        values = value[field]
        if not isinstance(values, list) or not 1 <= len(values) <= 100:
            raise AlertSourceError("invalid_request", f"Invalid {field}")
        result[field] = sorted({text(v, field, 200) for v in values})
        if "*" in result[field]:
            raise AlertSourceError("invalid_request", "Wildcard scope is forbidden")
    return result


def expected_revision(value, *, creating=False):
    if value is None and creating:
        return
    if type(value) is not int or value < 1:
        raise AlertSourceError("revision_conflict", "Expected current revision")
