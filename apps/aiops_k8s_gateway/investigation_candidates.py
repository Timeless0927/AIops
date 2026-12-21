"""Current alert candidate selection and a durable, local-only change feed.

Evidence and Investigation owners supply their public read seams. This module
owns only candidate identity, observed eligibility revisions and feed records.
All writes belong to the caller's Gateway transaction; no external I/O occurs.
"""
from __future__ import annotations

import hashlib
import json
import math
from contextlib import contextmanager

from aiops.contracts.dsh import canonical_json, validate
from . import investigation_candidate_schema  # noqa: F401
from .resource_targets import ResourceTargets
from .tool_registry import ToolRegistry, validate_arguments


class CandidateError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@contextmanager
def _atomic(conn):
    conn.execute("SAVEPOINT candidate_changes")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO candidate_changes")
        conn.execute("RELEASE candidate_changes")
        raise
    else:
        conn.execute("RELEASE candidate_changes")


def register_action_in(conn, *, investigation_id, input_id, action, created_at):
    """Register a newly published Gateway proposal, not execution authority."""
    if action["action_reference"] is None:
        return
    reference = canonical_json(action["action_reference"]).decode()
    existing = conn.execute("""SELECT input_id,action_hash,action_reference_json,created_at
        FROM investigation_action_candidates WHERE investigation_id=? AND action_id=? AND version=?""",
        (investigation_id, action["id"], action["version"])).fetchone()
    material = (input_id, action["hash"], reference, created_at)
    if existing is not None:
        if tuple(existing) != material:
            raise CandidateError("candidate_conflict")
        return
    conn.execute("""INSERT INTO investigation_action_candidates
        (investigation_id,action_id,version,input_id,action_hash,action_reference_json,created_at)
        VALUES (?,?,?,?,?,?,?)""", (investigation_id, action["id"], action["version"], *material))


class InvestigationCandidates:
    @staticmethod
    def proposal_binding_in(conn, investigation_id, action_id, version):
        """Read only the exact durable publication association, without eligibility/feed."""
        row = conn.execute("""SELECT input_id,action_hash,action_reference_json
            FROM investigation_action_candidates WHERE investigation_id=? AND action_id=? AND version=?""",
            (investigation_id, action_id, version)).fetchone()
        if row is None:
            return None
        return {"input_id": row["input_id"], "action_hash": row["action_hash"],
                "action_reference": json.loads(row["action_reference_json"])}

    def __init__(self, *, authorization, context_in, current_round_in, evidence_in, receipt_steps_in,
                 principal_in, cycle_in, append_event_in):
        self.authorization = authorization
        self.context_in, self.current_round_in = context_in, current_round_in
        self.evidence_in, self.receipt_steps_in = evidence_in, receipt_steps_in
        self.principal_in, self.cycle_in, self.append_event_in = principal_in, cycle_in, append_event_in

    @staticmethod
    def _request(conn, now):
        if not conn.in_transaction:
            raise CandidateError("transaction_required")
        if type(now) not in (int, float) or not math.isfinite(now):
            raise CandidateError("invalid_request")

    def candidate_in(self, conn, investigation_id, action_id, version, *, now):
        """Revalidate this exact proposal now, regardless of an old feed cursor."""
        self._request(conn, now)
        if not isinstance(investigation_id, str) or not isinstance(action_id, str) or type(version) is not int or version < 1:
            raise CandidateError("invalid_request")
        row = conn.execute("""SELECT * FROM investigation_action_candidates
            WHERE investigation_id=? AND action_id=? AND version=?""", (investigation_id, action_id, version)).fetchone()
        with _atomic(conn):
            return self._refresh(conn, dict(row), now) if row else None

    def read_candidate_in(self, conn, investigation_id, action_id, version, *, now):
        """Current exact proposal without materializing its eligibility feed."""
        self._request(conn, now)
        if not isinstance(investigation_id, str) or not isinstance(action_id, str) or type(version) is not int or version < 1:
            raise CandidateError("invalid_request")
        row = conn.execute("""SELECT * FROM investigation_action_candidates
            WHERE investigation_id=? AND action_id=? AND version=?""", (investigation_id, action_id, version)).fetchone()
        return self._current(conn, dict(row), now)[0] if row else None

    def list_candidates_in(self, conn, after_event_id, limit, now):
        """Materialize local changes before paging, including rows before cursor.

        Result and per-row memory are bounded. The retained local registry is
        scanned so time expiry/revocation needs neither a model result nor a job.
        """
        self._request(conn, now)
        if type(after_event_id) is not int or after_event_id < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise CandidateError("invalid_request")
        last = conn.execute("SELECT COALESCE(MAX(event_id),0) FROM investigation_candidate_changes").fetchone()[0]
        if after_event_id > last:
            raise CandidateError("invalid_cursor")
        with _atomic(conn):
            for row in conn.execute("""SELECT * FROM investigation_action_candidates
                ORDER BY created_at,investigation_id,action_id,version"""):
                self._refresh(conn, dict(row), now)
            rows = conn.execute("""SELECT * FROM investigation_candidate_changes
                WHERE event_id>? ORDER BY event_id LIMIT ?""", (after_event_id, limit + 1)).fetchall()
            items = [{"event_id": row["event_id"], **json.loads(row["payload_json"]),
                      "investigation_event_id": row["investigation_event_id"]} for row in rows[:limit]]
            return {"items": items, "next_after_event_id": items[-1]["event_id"] if items else after_event_id,
                    "has_more": len(rows) > limit}

    def _evaluate(self, conn, row, now):
        investigation_id = row["investigation_id"]
        incident_id = self.current_round_in(conn, investigation_id)
        principal = self.principal_in(conn, investigation_id)
        if principal is None or principal["user_id"] is not None:
            raise CandidateError("not_alert_principal")
        link, receipt = self.context_in(conn, investigation_id)
        if (link is None or receipt is None or receipt["input_id"] != row["input_id"]
                or receipt["session_hash"] is not None or receipt["capacity_class"] != "alert"
                or receipt["admission"] != "submitted" or receipt["publication"] != "published"
                or not receipt["projected"] or receipt["expected_result_schema"] != "investigation.v2"):
            raise CandidateError("not_published_alert_input")
        scope = self.authorization.authorize_alert_read_in(conn, investigation_id)
        resource = ResourceTargets.read_in(conn, scope.deployment_target_id)
        if (resource is None or json.loads(link["resource_snapshot_json"] or "null") != resource
                or scope.binding_fingerprint != link["binding_fingerprint"]):
            raise CandidateError("scope_changed")
        projection = self.evidence_in(conn, investigation_id, now=now)
        action = next((a for a in projection["recommended_actions"]
                       if a["id"] == row["action_id"] and a["version"] == row["version"]), None)
        if (action is None or action["hash"] != row["action_hash"]
                or canonical_json(action["action_reference"]).decode() != row["action_reference_json"]):
            raise CandidateError("action_changed")
        reference = validate("DshActionReference", action["action_reference"])
        registration = ToolRegistry.get_in(conn, reference["action_revision"])
        if (registration["tool_revision"] != reference["action_revision"] or registration["state"] != "enabled"
                or registration["risk"] != "mutate" or not registration.get("governed_action")
                or resource["resource_type"] not in registration["resource_types"]):
            raise CandidateError("action_unavailable")
        validate_arguments(registration, reference["arguments"])
        judgment = projection["judgment"]
        if (action["stale"] or action["gate"]["status"] != "complete" or judgment is None or not judgment["valid"]
                or judgment["evidence_gate_status"] != "complete"):
            raise CandidateError("evidence_incomplete")
        steps = {step["id"]: step for step in projection["evidence_steps"]}
        selected = [steps.get(step_id) for step_id in action["evidence_step_ids"]]
        if not selected or any(step is None or step["state"] != "succeeded" or not step["evidence_references"]
                or step["observed_at"] is None or step["expires_at"] is None
                or not 0 <= now - step["observed_at"] <= 300 or now > step["expires_at"] for step in selected):
            raise CandidateError("evidence_expired_or_missing")
        # The receipt seam verifies exact accepted fact digests and origin input;
        # UID never comes from model JSON, a label or a Catalog name.
        verified = self.receipt_steps_in(conn, investigation_id, receipt, now=now)
        anchors = []
        for step in verified:
            if step["source"] == "k8s" and step["state"] == "succeeded" and step["expires_at"] is not None and now <= step["expires_at"]:
                data = json.loads(step["result"])
                uid = data.get("uid")
                if isinstance(uid, str) and uid:
                    anchors.append((uid, step["id"], step["evidence_references"]))
        if not anchors or len({a[0] for a in anchors}) != 1:
            raise CandidateError("anchor_unavailable")
        uid, anchor_step, anchor_refs = anchors[0]
        return {"investigation_id": investigation_id, "incident_id": incident_id, "origin": "alert",
                "cycle_id": self.cycle_in(conn, incident_id), "input_id": row["input_id"],
                "id": row["action_id"], "version": row["version"], "stale": False,
                "created_at": row["created_at"], "gate_status": "complete", "action_reference": reference,
                "principal_id": principal["principal_id"], "proof_ref": principal["proof_ref"],
                "source_id": principal["source_id"], "auth_revision": principal["auth_revision"],
                "trigger": {"event_id": principal["trigger_event_id"], "alertname": principal["alertname"],
                            "fingerprint": principal["fingerprint"], "occurrence": principal["started_at"]},
                "target_id": resource["target_id"], "resource_type_revision": resource["resource_type"],
                "binding_fingerprint": scope.binding_fingerprint, "binding_id": resource["binding_id"],
                "binding_revision": resource["binding_revision"], "environment": resource["environment"],
                "anchor": {"metadata": {"uid": uid}}, "anchor_reference": {"step_id": anchor_step, "fact_refs": anchor_refs},
                "evidence_step_ids": action["evidence_step_ids"],
                "evidence_revision": hashlib.sha256(canonical_json({"steps": selected, "judgment": judgment})).hexdigest(),
                "expires_at": min(step["expires_at"] for step in [*selected, *verified]),
                "registration_seq": registration["seq"]}

    def _current(self, conn, row, now):
        try:
            candidate = self._evaluate(conn, row, now)
            reason = None
        except (ValueError, KeyError, TypeError) as exc:
            candidate, reason = None, getattr(exc, "code", "candidate_unavailable")
        material = {"candidate": candidate, "reason": reason}
        digest = hashlib.sha256(canonical_json(material)).hexdigest()
        revision = row["gate_revision"] + (digest != row["state_digest"])
        if candidate:
            candidate = {**candidate, "gate_revision": revision}
        return candidate, reason, digest, revision

    def _refresh(self, conn, row, now):
        candidate, reason, digest, revision = self._current(conn, row, now)
        state = "eligible" if candidate else "unavailable"
        if digest != row["state_digest"]:
            kind = "invalidated" if row["state"] == "eligible" and candidate is None else state
            payload = {"state": kind, "investigation_id": row["investigation_id"], "id": row["action_id"],
                       "version": row["version"], "created_at": row["created_at"], "gate_revision": revision,
                       "candidate": candidate, "reason": reason}
            event = self.append_event_in(conn, investigation_id=row["investigation_id"], event_type="candidate.changed",
                idempotency_key=f"candidate:{row['action_id']}:{row['version']}:{revision}",
                payload=payload, created_at=now)
            conn.execute("""UPDATE investigation_action_candidates SET state=?,state_digest=?,gate_revision=?
                WHERE investigation_id=? AND action_id=? AND version=?""",
                (state, digest, revision, row["investigation_id"], row["action_id"], row["version"]))
            conn.execute("""INSERT INTO investigation_candidate_changes
                (investigation_id,action_id,version,gate_revision,state,payload_json,investigation_event_id,created_at)
                VALUES (?,?,?,?,?,?,?,?)""", (row["investigation_id"], row["action_id"], row["version"], revision,
                kind, canonical_json(payload).decode(), event["id"], now))
        return candidate
