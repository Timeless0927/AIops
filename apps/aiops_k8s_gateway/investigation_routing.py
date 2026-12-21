"""Explicit migration routing, chosen inside the Investigation creation transaction."""

import hashlib
import json
import uuid

from aiops.contracts.dsh import canonical_json
from . import investigation_dispatch
from . import dsh_investigation_schema  # noqa: F401
from .alert_sources import AlertSources
from .resource_catalog import ResourceCatalog
from .resource_targets import ResourceTargets


def persist_alert_request_in(conn, *, trusted_ingress=None, **fields):
    from .investigation_dispatch import persist_diagnosis_request

    persist_diagnosis_request(conn, routing_version="dsh_alert_v1", **fields)
    investigation_id = fields["investigation_id"]
    row = conn.execute(
        """SELECT inc.* FROM investigations i JOIN incidents inc ON inc.id=i.incident_id
           WHERE i.id=? AND i.sequence=1 AND inc.origin='alert'""", (investigation_id,),
    ).fetchone()
    if row is None:
        raise ValueError("Automatic dsh routing requires a new Alert-origin first Investigation")
    target = ResourceCatalog.read_target_in(conn, row["deployment_target_id"])
    # Correlation is weaker than read authorization. Freeze only the exact trusted catalog identity.
    matches = target is not None and all(target[key] == row[column] for key, column in (
        ("deployment_target_id", "deployment_target_id"), ("binding_id", "resource_binding_id"),
        ("binding_revision", "binding_revision"), ("team_id", "team_id"), ("service_id", "service_id"),
        ("cluster_id", "cluster_id"), ("namespace", "namespace"), ("workload_kind", "workload_kind"),
        ("workload_name", "workload_name"),
    ))
    target = target if matches and target["workload_kind"] == "Deployment" else None
    conn.execute(
        """INSERT INTO dsh_investigations
           (investigation_id,request_id,native_id,ingress_verified,target_snapshot_json,binding_fingerprint,created_at,
            resource_snapshot_json) VALUES (?,?,?,0,?,?,?,?)""",
        (investigation_id, fields["request_id"], uuid.uuid4().hex,
         json.dumps(target) if target else None,
         hashlib.sha256(canonical_json(target)).hexdigest() if target else None, fields["now"],
         canonical_json(ResourceTargets.read_in(conn, target["deployment_target_id"])).decode() if target else None),
    )


def bind_alert_trigger_in(conn, investigation_id, *, event_id, proof, signal):
    """Freeze the accepted source trigger, never a legacy ingress bit or actor name."""
    current = AlertSources.require_current_in(conn, proof["proof_ref"], body_digest=proof["body_digest"],
                                              normalized_digest=proof["normalized_digest"])
    receipt = AlertSources.receipt_in(conn, event_id)
    row = conn.execute("SELECT incident_id,cycle_id FROM investigations WHERE id=?", (investigation_id,)).fetchone()
    if (row is None or row["cycle_id"] is None or receipt is None or receipt["disposition"] != "accepted"
            or receipt["proof_ref"] != current["proof_ref"] or receipt["incident_id"] != row["incident_id"]):
        raise ValueError("Alert principal requires its accepted trigger and observed cycle")
    conn.execute("""INSERT INTO investigation_principals
        (investigation_id,principal_id,trigger_event_id,proof_ref,source_id,auth_revision,
         body_digest,normalized_digest,alertname,fingerprint,started_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (investigation_id, "alert:" + investigation_id, event_id, proof["proof_ref"], proof["source_id"],
         proof["auth_revision"], proof["body_digest"], proof["normalized_digest"],
         signal.alertname, signal.fingerprint, signal.started_at))


def principal_in(conn, investigation_id):
    """Read the immutable principal association; absent historical associations stay unknown."""
    row = conn.execute("SELECT * FROM investigation_principals WHERE investigation_id=?", (investigation_id,)).fetchone()
    return dict(row) if row else None


def bind_user_principal_in(conn, investigation_id, user_id):
    conn.execute("INSERT INTO investigation_principals (investigation_id,principal_id,user_id) VALUES (?,?,?)",
                 (investigation_id, "user:" + investigation_id, user_id))


def is_dsh_investigation_in(conn, investigation_id):
    return investigation_dispatch.has_dsh_request_in(conn, investigation_id=investigation_id)


def is_dsh_lineage_in(conn, incident_id):
    return investigation_dispatch.has_dsh_request_in(conn, incident_id=incident_id)


def persist_handoff_in(conn, *, investigation_id, deployment_target_id, native_id, now, user_id=None):
    """Persist explicit dsh ownership without creating any dispatch request."""
    target = ResourceCatalog.read_target_in(conn, deployment_target_id)
    if target is None or target["workload_kind"] != "Deployment":
        raise ValueError("Handoff requires a currently bound Deployment")
    conn.execute(
        """INSERT INTO dsh_investigations
           (investigation_id,request_id,native_id,ingress_verified,target_snapshot_json,
            binding_fingerprint,created_at,start_policy,resource_snapshot_json) VALUES (?,NULL,?,0,?,?,?,'explicit',?)""",
        (investigation_id, native_id, canonical_json(target).decode(),
         hashlib.sha256(canonical_json(target)).hexdigest(), now,
         canonical_json(ResourceTargets.read_in(conn, deployment_target_id)).decode()),
    )
    if user_id is not None:
        bind_user_principal_in(conn, investigation_id, user_id)
