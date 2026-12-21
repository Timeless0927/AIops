"""Durable explicit planning; native input is submitted once and only read afterwards."""

import hashlib
import json
import logging
import threading
import time
import uuid

from aiops.contracts.dsh import canonical_json, validate
from aiops.contracts.dsh_change_planning import MAX_PLANNING_SNAPSHOT_BYTES, planning_digest
from .change_requests import ChangeRequestError
from .change_planning_boundary import validate_gateway_plan
from .dsh_runtime_client import DshRuntimeError
from .gateway_db import token_hash
from .change_request_projection import planning_submission as submission, latest_planning_in as latest_in

_SAFE_CODES = {
    "runtime_busy", "runtime_unavailable", "provider_not_ready", "profile_mismatch", "plugin_not_admitted",
    "model_revision_mismatch", "dispatch_uncertain", "native_failed", "native_interrupted", "invalid_plan",
    "planning_conflict", "planning_input_too_large", "planning_result_too_large", "unauthorized", "not_found",
    "proposal_forbidden", "scope_changed", "secure_input_unavailable", "cluster_not_ready",
}


class ChangePlanningDispatchError(ChangeRequestError):
    def __init__(self, row):
        super().__init__(row["error_code"], "Planning could not complete; read the saved receipt")
        self.change_request_id = row["change_request_id"]
        self.submission = submission(row)


class DshChangePlanning:
    def __init__(self, database, changes, access, runtime, admit_profile, *, model_status, process_epoch,
                 expired_retry_eligible, clock=time.time, id_factory=lambda: uuid.uuid4().hex):
        self.db, self.changes, self.access, self.runtime = database, changes, access, runtime
        self.admit_profile, self.model_status, self.epoch = admit_profile, model_status, process_epoch
        self.expired_retry_eligible, self.clock, self.id_factory = expired_retry_eligible, clock, id_factory

    def submit(self, session, action, payload, *, request_id, incident_id=None, change_request_id=None):
        actor_id, session_hash = session.actor.actor_id, token_hash(session.token)
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if action == "submit":
                value = self.changes.validate_input(action,payload)
                current = self.changes.find_create_in(conn,actor_id,value["idempotency_key"])
                if current and any(current[key] != expected for key,expected in (
                        ("incident_id",incident_id),("desired_outcome",value["desired_outcome"]),("context",value["context"]))):
                    raise ChangeRequestError("idempotency_conflict", "Key belongs to another request")
            else:
                current = self.changes.context_in(conn,change_request_id)
                value = self.changes.validate_input(action,payload,legacy=current["planning_engine"]=="legacy_v1")
            facts = self.access.facts_in(conn,actor_id=actor_id,session_hash=session_hash,
                incident_id=current["incident_id"] if current else incident_id,
                desired_outcome=current["desired_outcome"] if current else value["desired_outcome"])
            if current and current["planning_engine"] == "legacy_v1":
                self.changes.legacy_replay_in(conn,current,action,value,actor_id)
                return False,current["id"],None
            digest = hashlib.sha256(canonical_json({"capacity_class":"interactive","action":action,"actor_id":actor_id,"payload":value})).hexdigest()
            previous = latest_in(conn,current["id"]) if current else None
            replay = conn.execute("SELECT * FROM dsh_change_planning_inputs WHERE change_request_id=? AND idempotency_key=?",
                                  (current["id"],value["idempotency_key"])).fetchone() if current else None
            if replay:
                if replay["request_hash"] != digest:
                    raise ChangeRequestError("idempotency_conflict", "Key belongs to another input")
                self.access.secure_in(conn,current=current,actor_id=actor_id,planning=json.loads(replay["planning_json"]))
                return False,current["id"],submission(dict(replay))
            if previous and not previous["settled"]:
                code = "planning_unknown" if previous["admission"] == "uncertain" or previous["process_epoch"] != self.epoch else "planning_in_progress"
                raise ChangeRequestError(code, "Read the existing planning receipt")
            if previous and previous["error_code"] == "planning_input_too_large":
                raise ChangeRequestError("planning_input_too_large", "Create a smaller Change Request")
            created = current is None
            current = self.changes.reserve_planning_in(conn,current=current,action=action,value=value,actor_id=actor_id,
                incident_id=incident_id,expired_retry_eligible=self.expired_retry_eligible)
            planning = {"change_request_id":current["id"],"incident_id":current["incident_id"],
                        "desired_outcome":current["desired_outcome"],"context":current["context"],
                        "facts":facts,"inputs":current["inputs"]}
            self.access.secure_in(conn,current=current,actor_id=actor_id,planning=planning)
            input_id = self.id_factory()
            too_large = len(canonical_json(planning)) > MAX_PLANNING_SNAPSHOT_BYTES or len(planning["inputs"]) > 100
            conn.execute("""INSERT INTO dsh_change_planning_inputs
                (input_id,change_request_id,phase_id,base_revision_id,generation,action,idempotency_key,request_hash,
                 actor_id,session_hash,process_epoch,native_id,planning_json,input_digest,admission,settled,error_code,created_at,capacity_class)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (input_id,current["id"],current["phase"]["id"],current["revision"]["id"] if current["revision"] else None,
                 previous["generation"]+1 if previous else 1,action,value["idempotency_key"],digest,actor_id,session_hash,self.epoch,
                 "change-plan-"+input_id,canonical_json(planning).decode(),planning_digest(planning),
                 "rejected" if too_large else "reserved",int(too_large),"planning_input_too_large" if too_large else None,self.clock(),"interactive"))
            if too_large:
                self.changes.planning_event_in(conn,current["id"],"planning_failed",actor_id,
                    {"reason":"planning_input_too_large","input_id":input_id})
            conn.commit()
        if not too_large:
            self._dispatch(input_id,request_id)
        with self.db.connect() as conn:
            row = self._input_in(conn,input_id)
        if row["admission"] in {"rejected", "uncertain"}:
            raise ChangePlanningDispatchError(row)
        return created,current["id"],submission(row)

    @staticmethod
    def _input_in(conn, input_id):
        row = conn.execute("SELECT * FROM dsh_change_planning_inputs WHERE input_id=?",(input_id,)).fetchone()
        return dict(row) if row else None

    def _ready(self, request_id):
        if self.runtime is None:
            raise DshRuntimeError("runtime_unavailable", "Runtime is not configured")
        health = self.runtime.health()
        if self.admit_profile() != health["profile_digest"]:
            raise DshRuntimeError("profile_mismatch", "Runtime profile changed")
        status = self.model_status(request_id)
        revision = status.get("configuration_revision")
        runtime = status.get("runtime",{})
        if (not revision or status.get("readiness") != "ready" or runtime.get("state") != "ready"
                or runtime.get("active_model_revision") != revision or runtime.get("runtime_epoch") != health["runtime_epoch"]):
            raise DshRuntimeError("provider_not_ready", "Model Provider is not ready")
        return health,revision

    def _revalidate_in(self, conn, row):
        current = self.changes.context_in(conn,row["change_request_id"])
        latest = latest_in(conn,current["id"])
        if (not latest or latest["input_id"] != row["input_id"] or latest["generation"] != row["generation"]
                or current["phase"]["id"] != row["phase_id"] or current["phase"]["status"] != "planning"
                or any(current["phase"][key] for key in ("approval_status","execution_status","orchestration_status","reconciliation_status","availability_status"))
                or (current["revision"]["id"] if current["revision"] else None) != row["base_revision_id"]):
            raise ChangeRequestError("planning_conflict", "Planning context changed")
        frozen = json.loads(row["planning_json"])
        if current["inputs"] != frozen["inputs"] or any(current[key] != frozen[key] for key in ("desired_outcome","context","incident_id")):
            raise ChangeRequestError("planning_conflict", "Planning input changed")
        facts = self.access.facts_in(conn,actor_id=row["actor_id"],session_hash=row["session_hash"],
                                    incident_id=current["incident_id"],desired_outcome=current["desired_outcome"])
        if facts != frozen["facts"]:
            raise ChangeRequestError("scope_changed", "Planning facts changed")
        allowed = self.access.secure_in(conn,current=current,actor_id=row["actor_id"],planning=frozen)
        return facts,allowed

    def _dispatch(self, input_id, request_id):
        attempted = False
        try:
            health,revision = self._ready(request_id)
            with self.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = self._input_in(conn,input_id)
                self._revalidate_in(conn,row)
                outbound = {"purpose":"change_plan","operation_id":input_id,"action":"start", "model_revision":revision,
                    "capacity_class":row["capacity_class"],
                    "runtime_epoch":health["runtime_epoch"],"profile_digest":health["profile_digest"],
                    "input_digest":row["input_digest"],"planning":json.loads(row["planning_json"])}
                validate("DshRuntimeInput",outbound)
                conn.execute("UPDATE dsh_change_planning_inputs SET model_revision=?,profile_digest=?,runtime_epoch=? WHERE input_id=?",
                             (revision,health["profile_digest"],health["runtime_epoch"],input_id))
            again,again_revision = self._ready(request_id)
            if again != health or revision != again_revision:
                raise DshRuntimeError("model_revision_mismatch", "Runtime configuration changed")
            with self.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                self._revalidate_in(conn,self._input_in(conn,input_id))
            attempted = True
            receipt = self.runtime.submit(row["native_id"],outbound)
            if any(receipt.get(k) != expected for k,expected in (
                    ("operation_id",input_id),("native_id",row["native_id"]),("model_revision",revision),
                    ("runtime_epoch",health["runtime_epoch"]),("capacity_class",row["capacity_class"]),("accepted",True))):
                raise DshRuntimeError("invalid_runtime_response", "Receipt mismatch",uncertain=True)
            with self.db.connect() as conn:
                conn.execute("UPDATE dsh_change_planning_inputs SET admission='submitted',execution='running' WHERE input_id=? AND settled=0",(input_id,))
        except Exception as exc:
            uncertain = getattr(exc,"uncertain",attempted)
            self._fail(input_id,getattr(exc,"code","dispatch_uncertain" if attempted else "runtime_unavailable"),uncertain=uncertain)
            return
        self.reconcile(input_id)

    def _fail_in(self, conn, row, code, *, uncertain=False, execution=None):
        code = "dispatch_uncertain" if uncertain else code if code in _SAFE_CODES else "invalid_plan"
        terminal = execution in {"completed", "interrupted", "failed"}
        next_admission = "uncertain" if uncertain else "submitted" if terminal or row["admission"] == "submitted" else "rejected"
        next_execution = "unknown" if uncertain else execution or row["execution"]
        target = (next_admission, next_execution, code, int(not uncertain))
        current = tuple(row[key] for key in ("admission", "execution", "error_code", "settled"))
        if row["projected"] or current == target:
            return
        changed = conn.execute(
            """UPDATE dsh_change_planning_inputs SET admission=?,execution=?,error_code=?,settled=?
               WHERE input_id=? AND projected=0 AND settled=0""", (*target, row["input_id"]),
        )
        if changed.rowcount:
            self.changes.planning_event_in(conn,row["change_request_id"],"planning_failed",row["actor_id"],
                                           {"reason":code,"input_id":row["input_id"]})

    def _fail(self, input_id, code, **kwargs):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._input_in(conn,input_id)
            if row and not row["settled"]:
                self._fail_in(conn,row,code,**kwargs)

    def reconcile(self, input_id):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._input_in(conn,input_id)
            if not row or row["settled"]:
                return
            if row["admission"] == "reserved":
                if row["process_epoch"] == self.epoch:
                    return
                self._fail_in(conn,row,"dispatch_uncertain",uncertain=True)
        if self.runtime is None:
            return
        try:
            health = self.runtime.health(require_ready=False)
            view = self.runtime.change_plan_result(row["native_id"],runtime_epoch=health["runtime_epoch"])
            validate("DshRuntimeChangePlanView",view)
        except (DshRuntimeError,ValueError,TypeError,RecursionError):
            self._fail(input_id,"dispatch_uncertain",uncertain=True)
            return
        matches = row["capacity_class"] is not None and view["runtime_epoch"] == health["runtime_epoch"] and all(view.get(k) == row[name] for k,name in (
            ("native_id","native_id"),("input_operation_id","input_id"),("model_revision","model_revision"),
            ("input_runtime_epoch","runtime_epoch"),("input_profile_digest","profile_digest"),("input_digest","input_digest"),
            ("capacity_class","capacity_class")))
        terminal = view["execution"] in {"completed","interrupted","failed"}
        proof = (min(view["turn_start_seq"], view["input_seq"]) >= 0
                 and view["turn_end_seq"] > max(view["input_seq"], view["turn_start_seq"]))
        if not matches or view["execution"] in {"unknown","not_started"} or terminal and not proof:
            self._fail(input_id,"dispatch_uncertain",uncertain=True)
            return
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            live = self._input_in(conn,input_id)
            if live["settled"]:
                return
            if not terminal:
                conn.execute("UPDATE dsh_change_planning_inputs SET execution='running' WHERE input_id=?",(input_id,))
                return
            if view["execution"] != "completed":
                self._fail_in(conn,live,"native_"+view["execution"],execution=view["execution"])
                return
            conn.execute("SAVEPOINT publish_plan")
            try:
                facts,allowed = self._revalidate_in(conn,live)
                result = parse_output(view,live)
                if set(self.access.secure_inputs.planning_placeholders(result)) - set(allowed):
                    raise ChangeRequestError("invalid_plan", "Plan introduced a Secure Input reference")
                self.access.draft_in(conn,facts=facts,actor_id=live["actor_id"],result=result)
                self.changes.publish_planning_result_in(conn,change_request_id=live["change_request_id"],actor_id=live["actor_id"],
                    raw_result=result,cluster_id=facts["resource"]["cluster_id"],phase_id=live["phase_id"],base_revision_id=live["base_revision_id"])
                conn.execute("UPDATE dsh_change_planning_inputs SET admission='submitted',execution='completed',settled=1,projected=1,error_code=NULL WHERE input_id=?",(input_id,))
            except Exception as exc:
                conn.execute("ROLLBACK TO publish_plan")
                self._fail_in(conn,live,getattr(exc,"code","invalid_plan"),execution="completed")
            finally:
                conn.execute("RELEASE publish_plan")

    def reconcile_due(self, *, limit=20):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT input_id FROM dsh_change_planning_inputs WHERE settled=0 ORDER BY reconcile_order,rowid LIMIT ?",(limit,)).fetchall()
            order = conn.execute("SELECT COALESCE(MAX(reconcile_order),0)+1 FROM dsh_change_planning_inputs").fetchone()[0]
            conn.executemany("UPDATE dsh_change_planning_inputs SET reconcile_order=? WHERE input_id=?",((order,row[0]) for row in rows))
        for row in rows:
            try:
                self.reconcile(row[0])
            except Exception:
                logging.error("Change planning reconciliation failed")
        return len(rows)


def parse_output(view, row):
    if view["error_code"]:
        raise ChangeRequestError(view["error_code"] if view["error_code"] in {"planning_result_too_large","invalid_plan"} else "invalid_plan", "Native plan is unavailable")
    if view["tool_activity"] != "none" or view["output"] is None:
        raise ChangeRequestError("invalid_plan", "Native plan is incomplete or used tools")
    output = view["output"]
    encoded = output["text"].encode()
    if len(encoded) != output["utf8_bytes"] or hashlib.sha256(encoded).hexdigest() != output["sha256"]:
        raise ChangeRequestError("invalid_plan", "Native plan digest mismatch")
    def unique(pairs):
        result = {}
        for key,value in pairs:
            if key in result:
                raise ValueError("duplicate field")
            result[key] = value
        return result
    value = json.loads(output["text"],object_pairs_hook=unique,parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite value")))
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if depth > 64:
            raise ValueError("Plan JSON is too deep")
        if isinstance(item, dict):
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
    return validate_gateway_plan(json.loads(row["planning_json"]),value)


def start_change_planning(planning, *, stop_event=None):
    stop = stop_event or threading.Event()
    def run():
        while not stop.is_set():
            try:
                planning.reconcile_due()
            except Exception:
                logging.error("Change planning worker failed")
            stop.wait(1)
    worker = threading.Thread(target=run,name="dsh-change-planning",daemon=True)
    worker.start()
    return worker
