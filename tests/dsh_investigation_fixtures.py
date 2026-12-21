"""Controlled external seams; real Gateway DB, identities and Connector journal."""

import copy
import json
import hashlib

from aiops.contracts.dsh import encode_cursor
from apps.aiops_k8s_gateway.alertmanager_webhook import handle_http_request
from apps.aiops_k8s_gateway.alert_source_credentials import AlertSourceCredentials
from apps.aiops_k8s_gateway.alert_sources import AlertSources
from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
from apps.aiops_k8s_gateway.incident import IncidentService
from apps.aiops_k8s_gateway.investigation_routing import persist_alert_request_in
from dsh_gateway_fixtures import gateway_state


class Runtime:
    digest = "a" * 64
    revision = "model-v1"
    epoch = "runtime-epoch-1"

    def __init__(self, *, result_schema="investigation.v2"):
        self.result_schema = result_schema
        self.inputs = []
        self.views = {}
        self.busy = False
        self.lose_receipt = False
        self.available = True
        self.before_submit = None
        self.before_view = None

    def health(self, *, require_ready=True):
        if not self.available and require_ready:
            raise DshRuntimeError("runtime_unavailable", "unavailable")
        return {"tool_proxy": "disabled", "ready": self.available, "runtime_epoch": self.epoch, "profile_digest": self.digest}

    def submit(self, native_id, payload):
        if self.busy:
            raise DshRuntimeError("runtime_busy", "busy")
        if self.before_submit:
            self.before_submit()
        self.inputs.append(copy.deepcopy(payload))
        previous = self.views.get(native_id, {})
        seq = previous.get("turn_end_seq", -1) + 1
        refs = [fact["fact_id"] for fact in payload["facts"]]
        answer = {"schema_version": self.result_schema, "summary": "Deployment 存在不可用副本，需补充 metrics/logs",
                  "fact_refs": refs, "findings": [{"cause": "副本可用性不足", "fact_refs": refs, "confidence": "low"}],
                  "recommendations": [{"summary": "补齐证据后考虑受控重启", "change_intent": "controlled_restart",
                                       "fact_refs": refs, "safeguards": ["先补齐 metrics/logs 并走显式审批"]}],
                  "next_verification": ["确认未就绪原因"]}
        if self.result_schema == "investigation.v2":
            answer["recommendations"][0]["action_reference"] = None
        self.views[native_id] = {
            "capacity_class": payload["capacity_class"], "input_runtime_epoch": payload["runtime_epoch"],
            "input_profile_digest": payload["profile_digest"],
            "native_id": native_id, "runtime_epoch": self.epoch, "profile_digest": self.digest,
            "model_revision": self.revision, "input_operation_id": payload["operation_id"],
            "input_seq": seq, "turn_start_seq": seq + 1, "turn_end_seq": seq + 3,
            "stop_reason": None, "execution": "completed", "cursor": encode_cursor(native_id, self.epoch, seq + 3),
            "result": {"text": json.dumps(answer), "fact_refs": refs},
        }
        if self.lose_receipt:
            raise DshRuntimeError("dispatch_uncertain", "lost response", uncertain=True)
        return {"operation_id": payload["operation_id"], "native_id": native_id, "runtime_epoch": self.epoch,
                "capacity_class": payload["capacity_class"],
                "accepted": True, "model_revision": self.revision}

    def view(self, native_id, *, runtime_epoch):
        if self.before_view:
            self.before_view()
        return copy.deepcopy(self.views.get(native_id, {
            "capacity_class": None, "input_runtime_epoch": None, "input_profile_digest": None,
            "native_id": native_id, "runtime_epoch": self.epoch, "profile_digest": self.digest,
            "model_revision": None, "input_operation_id": None, "input_seq": -1, "turn_start_seq": -1,
            "stop_reason": None, "turn_end_seq": -1, "execution": "not_started", "cursor": encode_cursor(native_id, self.epoch, -1),
        }))


def setup(tmp_path, *, runtime=None):
    state = gateway_state(tmp_path)
    sources = configure_source(state, tmp_path)
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database), clock=lambda: state.now[0],
                                persist_alert_request_in=persist_alert_request_in, alert_sources=sources)
    incidents.test_sources = sources
    runtime = Runtime() if runtime is None else runtime
    core = DshInvestigations(
        state.database, state.reads, runtime, lambda: runtime.digest, authorization=state.authorization, process_epoch="gateway-epoch-1",
        model_status=lambda _: {"readiness": "ready", "configuration_revision": runtime.revision,
                               "runtime": {"state": "ready", "active_model_revision": runtime.revision, "runtime_epoch": runtime.epoch}},
        clock=lambda: state.now[0], automatic_investigation_enabled=True,
    )
    return state, incidents, core, runtime


def configure_source(state, tmp_path, *, source="test-source", allowed_target_ids=None):
    """Real credential/source owner with a dedicated, temporary test-only secret."""
    secret = b"fake-dsh-investigation-only-secret"
    secret_file = tmp_path / "source.secret"
    secret_file.write_bytes(secret)
    credentials = AlertSourceCredentials([dict(ref="test-credential", source_id=source, generation="1", mode="bearer",
        secret_file=str(secret_file), secret_sha256=hashlib.sha256(secret).hexdigest())])
    sources = AlertSources(state.database, credentials=credentials, catalog=state.catalog,
        connector_identity=ConnectorIdentity(state.database), clock=lambda: state.now[0])
    sources.configure(source, expected_revision=None, config=dict(adapter="alertmanager", enabled=True, auth_mode="bearer",
        credential_ref="test-credential", allowed_cluster_ids=["cluster-test"],
        allowed_target_ids=allowed_target_ids or [state.target_id]), session=state.session("admin"), reason="local fixture",
        request_id="fixture-source")
    return sources


def ingest(incidents, monkeypatch, *, authenticated=True, labels=None):
    monkeypatch.delenv("ALERTMANAGER_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("AIOPS_ALERTMANAGER_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", raising=False)
    if authenticated:
        monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "ingress-secret")
    body = {"alerts": [{"status": "firing", "fingerprint": "signal-1", "startsAt": "2026-10-26T00:00:00Z", "labels": {
        "alertname": "DeploymentUnavailable", "severity": "warning", "cluster": "cluster-test",
        "namespace": "shop", "deployment": "checkout", **(labels or {})}, "annotations": {"summary": "告警"}}]}
    if authenticated:
        sources = incidents.test_sources
        verified = sources.authenticate("test-source", json.dumps(body).encode(),
            {"Authorization": "Bearer fake-dsh-investigation-only-secret"}, "fixture-receive")
        result = incidents.ingest_source(verified.signals, verified_ingress=verified, request_id=verified.request_id)
        incident_id = result["receipts"][0]["incident_id"]
    else:
        status, result = handle_http_request(json.dumps(body).encode(), {}, incidents)
        assert status == 200, result
        incident_id = result["incidents"][0]["incident_id"]
    snapshot = incidents.workbench(incident_id, team_ids=None, actor_capabilities=["view_incident"])
    return incident_id, snapshot["investigation"]["id"]


def query_count(state):
    with state.database.connect() as conn:
        return conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0]


def current_view(runtime):
    return next(iter(runtime.views.values()))


def change_answer(runtime, change):
    view = current_view(runtime)
    value = json.loads(view["result"]["text"])
    change(value)
    view["result"]["text"] = json.dumps(value)
