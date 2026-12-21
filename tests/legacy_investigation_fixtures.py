"""Saved legacy Investigation material shared by current Handoff consumers.

These rows describe an already-existing alert Incident, queued Investigation,
request and lifecycle event. They do not invoke ingestion, route a new request,
run a legacy writer or create Handoff, Human Input, pin or receipt records.
"""

from types import SimpleNamespace


def load_legacy_investigation(database, *, signal, target_id=None, attempted=False):
    """Load one fixed historical round; optional resource IDs must already exist."""
    cluster_id = signal.cluster_id
    with database.connect() as conn:
        resource = None
        if target_id is not None:
            resource = conn.execute(
                "SELECT t.namespace,t.workload_kind,t.workload_name,b.id AS binding_id,"
                "b.revision,b.service_id,b.team_id FROM deployment_targets t "
                "JOIN resource_bindings b ON b.deployment_target_id=t.id "
                "WHERE t.id=? AND t.cluster_id=?", (target_id, cluster_id),
            ).fetchone()
            assert resource is not None
        incident = {
            "id": "legacy-incident-saved", "title": signal.alertname, "severity": signal.severity,
            "status": "active", "created_at": 1000.0, "updated_at": 1000.0,
            "cluster_id": cluster_id, "namespace": resource["namespace"] if resource else signal.namespace,
            "alertname": signal.alertname, "binding_status": "bound" if resource else "unbound",
            "correlation_key": "saved-legacy:HighErrorRate", "deployment_target_id": target_id,
            "resource_binding_id": resource["binding_id"] if resource else None,
            "binding_revision": resource["revision"] if resource else None,
            "service_id": resource["service_id"] if resource else None,
            "team_id": resource["team_id"] if resource else None,
            "workload_kind": resource["workload_kind"] if resource else signal.workload_kind,
            "workload_name": resource["workload_name"] if resource else signal.workload_name,
            "revision": 1, "lifecycle_state": "firing", "resolved_at": None, "reopened_at": None,
            "evidence_revision": 0, "origin": "alert", "cycle_id": 1,
        }
        investigation = {
            "id": "legacy-investigation-saved", "incident_id": incident["id"], "sequence": 1,
            "status": "queued", "created_at": 1000.0, "updated_at": 1000.0, "cycle_id": 1,
        }
        request = {
            "id": "legacy-request-saved", "investigation_id": investigation["id"],
            "status": "pending", "attempt_count": 1 if attempted else 0,
            "next_attempt_at": 1000.0, "deadline_at": 1900.0, "last_error": None,
            "result_hash": None, "result_json": None, "outcome": None,
            "created_at": 1000.0, "updated_at": 1000.0, "accepted_at": None,
            "routing_version": "legacy_v1",
        }
        event = {
            "investigation_id": investigation["id"], "event_id": 1,
            "idempotency_key": "lifecycle:queued", "event_type": "investigation.lifecycle",
            "actor_id": None, "payload_json": '{"from":null,"reason":"alert_signal","to":"queued"}',
            "content_hash": "e66d041d0ae0ce7812ef4c12486b26594c067234df1986f6e00d1ba34f90f8e0",
            "created_at": 1000.0,
        }
        conn.execute(
            "INSERT INTO incidents (id,title,severity,status,created_at,updated_at,cluster_id,namespace,"
            "alertname,binding_status,correlation_key,deployment_target_id,resource_binding_id,"
            "binding_revision,service_id,team_id,workload_kind,workload_name,revision,lifecycle_state,"
            "resolved_at,reopened_at,evidence_revision,origin,cycle_id) "
            "VALUES (:id,:title,:severity,:status,:created_at,:updated_at,:cluster_id,:namespace,"
            ":alertname,:binding_status,:correlation_key,:deployment_target_id,:resource_binding_id,"
            ":binding_revision,:service_id,:team_id,:workload_kind,:workload_name,:revision,:lifecycle_state,"
            ":resolved_at,:reopened_at,:evidence_revision,:origin,:cycle_id)", incident,
        )
        conn.execute(
            "INSERT INTO investigations (id,incident_id,sequence,status,created_at,updated_at,cycle_id) "
            "VALUES (:id,:incident_id,:sequence,:status,:created_at,:updated_at,:cycle_id)", investigation,
        )
        conn.execute(
            "INSERT INTO diagnosis_requests (id,investigation_id,status,attempt_count,next_attempt_at,"
            "deadline_at,last_error,result_hash,result_json,outcome,created_at,updated_at,accepted_at,routing_version) "
            "VALUES (:id,:investigation_id,:status,:attempt_count,:next_attempt_at,:deadline_at,:last_error,"
            ":result_hash,:result_json,:outcome,:created_at,:updated_at,:accepted_at,:routing_version)", request,
        )
        conn.execute(
            "INSERT INTO investigation_events (investigation_id,event_id,idempotency_key,event_type,"
            "actor_id,payload_json,content_hash,created_at) "
            "VALUES (:investigation_id,:event_id,:idempotency_key,:event_type,:actor_id,:payload_json,"
            ":content_hash,:created_at)", event,
        )
        assert dict(conn.execute("SELECT * FROM incidents WHERE id=?", (incident["id"],)).fetchone()) == incident
        assert dict(conn.execute("SELECT * FROM investigations WHERE id=?", (investigation["id"],)).fetchone()) == investigation
        assert dict(conn.execute("SELECT * FROM diagnosis_requests WHERE id=?", (request["id"],)).fetchone()) == request
        assert dict(conn.execute(
            "SELECT * FROM investigation_events WHERE investigation_id=? AND event_id=1",
            (investigation["id"],),
        ).fetchone()) == event
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    return SimpleNamespace(incident=incident, investigation=investigation, request=request, event=event)
