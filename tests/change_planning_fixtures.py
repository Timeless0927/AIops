"""Real Gateway owners and SQLite; only native transport is controlled."""
import base64
import copy
import hashlib
import itertools
import json
import uuid
from dataclasses import dataclass
from functools import partial

from apps.aiops_k8s_gateway import main as _migrations  # noqa: F401
from apps.aiops_k8s_gateway.change_plan_phases import ChangePlanPhases
from apps.aiops_k8s_gateway.change_planning_access import ChangePlanningAccess
from apps.aiops_k8s_gateway.change_requests import ChangeRequests
from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
from apps.aiops_k8s_gateway.dsh_change_planning import DshChangePlanning
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.incident import IncidentService
from apps.aiops_k8s_gateway.kubernetes_change_authorities import KubernetesChangeAuthorities
from apps.aiops_k8s_gateway.kubernetes_change_validation import KubernetesChangeValidation
from apps.aiops_k8s_gateway.kubernetes_phase_approvals import KubernetesPhaseApprovals
from apps.aiops_k8s_gateway.secure_inputs import SecureInputs
from dsh_gateway_fixtures import gateway_state
from dsh_investigation_fixtures import ingest


def draft(*, namespace="shop", name="checkout", value=3):
    return {"status": "validating", "plan": {"summary": "Adjust checkout capacity", "changes": [{
        "target": {"api_version": "apps/v1", "kind": "Deployment", "namespace": namespace, "name": name},
        "operation": "patch", "payload": [{"op": "replace", "path": "/spec/replicas", "value": value}],
        "post_checks": [{"type": "workload_rollout"}],
    }]}}


class Runtime:
    digest, revision, epoch = "a" * 64, "model-planning-1", "runtime-planning-1"

    def __init__(self):
        self.calls, self.views = [], {}
        self.result = {"status": "needs_input", "question": "Which stable revision should be used?"}
        self.running, self.busy, self.lose_receipt, self.unavailable = False, False, False, False
        self.before_result = None

    def health(self, *, require_ready=True):
        if self.unavailable:
            raise DshRuntimeError("runtime_unavailable", "controlled outage")
        return {"tool_proxy": "disabled", "ready": True, "runtime_epoch": self.epoch, "profile_digest": self.digest}

    def submit(self, native_id, value):
        if self.busy:
            raise DshRuntimeError("runtime_busy", "controlled busy")
        self.calls.append((native_id, copy.deepcopy(value)))
        self.views[native_id] = {
            "capacity_class": value["capacity_class"],
            "native_id": native_id, "runtime_epoch": self.epoch,
            "input_operation_id": value["operation_id"], "model_revision": value["model_revision"],
            "input_runtime_epoch": value["runtime_epoch"], "input_profile_digest": value["profile_digest"],
            "input_digest": value["input_digest"], "input_seq": 1, "turn_start_seq": 0,
            "turn_end_seq": -1, "execution": "running", "tool_activity": "none", "output": None, "error_code": None,
        }
        if not self.running:
            self.finish(native_id, self.result)
        if self.lose_receipt:
            raise DshRuntimeError("dispatch_uncertain", "controlled lost receipt", uncertain=True)
        return {"native_id": native_id, "operation_id": value["operation_id"], "runtime_epoch": value["runtime_epoch"],
                "capacity_class": value["capacity_class"],
                "model_revision": value["model_revision"], "accepted": True}

    def finish(self, native_id, value):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        self.views[native_id].update(execution="completed", turn_end_seq=3, output={
            "text": text, "sha256": hashlib.sha256(text.encode()).hexdigest(), "utf8_bytes": len(text.encode()),
        })

    def change_plan_result(self, native_id, *, runtime_epoch):
        if self.before_result:
            self.before_result()
        if native_id not in self.views:
            raise DshRuntimeError("history_unavailable", "controlled absent history")
        return copy.deepcopy(self.views[native_id])


def seed_change(changes, database, *, result, incident_id="incident-1", actor_id="operator",
                desired_outcome="scale checkout-api", context="load increased", idempotency_key="change-1",
                cluster_id="cluster-prod", change_request_id=None, phase_id=None):
    """Seed a legacy draft for downstream governance; this is not a planning transport."""
    change_request_id = change_request_id or "fixture-change-" + uuid.uuid4().hex
    phase_id = phase_id or "fixture-phase-" + uuid.uuid4().hex
    with database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""INSERT INTO change_requests(id,incident_id,actor_id,desired_outcome,context,idempotency_key,created_at,updated_at)
                        VALUES(?,?,?,?,?,?,1,1)""", (change_request_id,incident_id,actor_id,desired_outcome,context,idempotency_key))
        conn.execute("INSERT INTO change_plan_phases(id,change_request_id,sequence,status,created_at,updated_at) VALUES(?,?,1,'planning',1,1)",
                     (phase_id,change_request_id))
        changes.publish_planning_result_in(conn, change_request_id=change_request_id, actor_id=actor_id,
            raw_result=result, cluster_id=cluster_id, phase_id=phase_id, base_revision_id=None)
    return True, changes.get(change_request_id)


@dataclass
class Scene:
    state: object
    incidents: object
    changes: object
    access: object
    approvals: object
    authorities: object
    secure: object
    validation: object
    runtime: object
    core: object
    incident_id: str
    session: object

    def submit(self, key="create-1", **extra):
        return self.core.submit(self.session, "submit", {"desired_outcome": "Restore checkout availability", "context": "",
                                "idempotency_key": key, **extra}, incident_id=self.incident_id, request_id="planning-test")

    def item(self, request_id):
        return self.changes.project_for_actor(self.changes.get(request_id), actor_id=self.session.actor.actor_id,
                                             phase_access=self.approvals.access_for_projection)

    def restart(self):
        self.core.epoch = "gateway-after-restart"
        return self.core


def setup(tmp_path, monkeypatch):
    state = gateway_state(tmp_path, capabilities=["validate", "execute"])
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database), clock=lambda: state.now[0])
    incident_id, _ = ingest(incidents, monkeypatch)
    authorities = KubernetesChangeAuthorities(state.database, user_active_in=IdentityAdministration.user_active_in,
                                            enrollments=state.enrollments, catalog=state.catalog, clock=lambda: state.now[0])
    authorities.create(user_id=state.users["alice"], environment="prod", scope_type="cluster", scope={"cluster_id": "cluster-test"},
                       actor_id="setup", reason="controlled planning", request_id="planning-authority")
    key_path = tmp_path / "secure.key"
    key_path.write_bytes(base64.urlsafe_b64encode(b"k" * 32))
    secure = SecureInputs(state.database, key_path=key_path, clock=lambda: state.now[0])
    validation = KubernetesChangeValidation(commands=state.commands, enrollments=state.enrollments, secure_inputs=secure)
    approvals = KubernetesPhaseApprovals(state.database, enrollments=state.enrollments, authorities=authorities,
                                        phases=ChangePlanPhases(), validation=validation, clock=lambda: state.now[0])
    access = ChangePlanningAccess(incidents, authorities, secure, clock=lambda: state.now[0])
    changes = ChangeRequests(state.database, validation=validation, clock=lambda: state.now[0],
                            planning_actions_in=partial(access.allowed_actions_in, expired_retry_eligible=approvals.expired_retry_eligible_in))
    runtime, ids = Runtime(), itertools.count(1)
    core = DshChangePlanning(state.database, changes, access, runtime, lambda: runtime.digest,
        model_status=lambda _: {"readiness": "ready", "configuration_revision": runtime.revision,
                               "runtime": {"state": "ready", "active_model_revision": runtime.revision, "runtime_epoch": runtime.epoch}},
        process_epoch="gateway-planning-1", expired_retry_eligible=approvals.expired_retry_eligible_in,
        clock=lambda: state.now[0], id_factory=lambda: f"planning-{next(ids)}")
    return Scene(state, incidents, changes, access, approvals, authorities, secure, validation, runtime, core, incident_id, state.session())


def command_count(scene):
    with scene.state.database.connect() as conn:
        return conn.execute("SELECT count(*) FROM connector_commands WHERE action='validate_kubernetes_change'").fetchone()[0]
