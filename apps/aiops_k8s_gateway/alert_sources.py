"""Gateway-owned source configuration, authentication and durable reception facts."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass, field

from aiops.contracts.alert_sources import (
    AlertSourceError, NormalizedSignal, canonical, configuration, expected_revision,
    identifier, normalize_payload, normalized_digest, text,
)
from aiops.domain.identity import AuthSession, IdentityError
from . import alert_source_schema as _schema  # noqa: F401 - register before connect
from .gateway_audit import GatewayAudit
from .identity_administration import IdentityAdministration
from .resource_targets import ResourceTargets


@dataclass(frozen=True)
class VerifiedIngress:
    source_id: str
    auth_revision: int
    request_id: str
    body_digest: str
    normalized_digest: str
    verified_at: float
    signals: tuple[NormalizedSignal, ...]
    _credential_digest: str = field(repr=False)
    _seal: object = field(repr=False)

    def _claims(self):
        return (self.source_id, self.auth_revision, self.request_id, self.body_digest,
                self.normalized_digest, self.verified_at, self._credential_digest)


class AlertSources:
    def __init__(self, database, *, credentials, catalog, connector_identity, clock=time.time,
                 id_factory=None, audit=None):
        self._database, self._credentials = database, credentials
        self._catalog, self._connector_identity = catalog, connector_identity
        self._clock = clock
        self._id = id_factory or (lambda prefix: f"{prefix}-{uuid.uuid4().hex}")
        self._audit = audit or GatewayAudit(database, clock=clock)
        self._seal = object()

    @staticmethod
    def _current_in(conn, source_id):
        return conn.execute(
            """SELECT r.* FROM alert_sources s JOIN alert_source_revisions r
               ON r.source_id=s.source_id AND r.auth_revision=s.current_revision WHERE s.source_id=?""",
            (source_id,),
        ).fetchone()

    @staticmethod
    def _view(row):
        return {"source_id": row["source_id"], "auth_revision": row["auth_revision"],
                "revoked": bool(row["revoked"]), "config": json.loads(row["config_json"])}

    def get(self, source_id):
        identifier(source_id)
        with self._database.connect() as conn:
            row = self._current_in(conn, source_id)
            return self._view(row) if row is not None else None

    def _scope_in(self, conn, config):
        clusters = config["allowed_cluster_ids"]
        if any(not self._connector_identity.is_cluster_registered_in(conn, c) for c in clusters):
            raise AlertSourceError("invalid_scope", "Source requires registered clusters")
        for target_id in config["allowed_target_ids"]:
            target = self._catalog.read_target_in(conn, target_id)
            live = ResourceTargets.read_in(conn, target_id)
            if (target is None or target["cluster_id"] not in clusters
                    or live is None or live["resource_type"] != "k8s.deployment@1"
                    or target["workload_kind"] != "Deployment"):
                raise AlertSourceError("invalid_scope", "Source requires current Deployment targets in its clusters")

    @staticmethod
    def validate_signal_scope_in(conn, config, signal, resource):
        if signal.cluster_id not in config["allowed_cluster_ids"]:
            raise AlertSourceError("invalid_scope", "Alert outside configured clusters")
        if resource is not None:
            target = ResourceTargets.read_in(conn, resource["deployment_target_id"])
            if (target is None or target["resource_type"] != "k8s.deployment@1"
                    or resource["deployment_target_id"] not in config["allowed_target_ids"]):
                raise AlertSourceError("invalid_scope", "Alert outside configured targets")

    def _admin_in(self, conn, session):
        if type(session) is not AuthSession:
            raise IdentityError("unauthorized", "Current authentication required")
        IdentityAdministration.require_admin_in(conn, session, now=self._clock())

    def configure(self, source_id, *, expected_revision: int | None, config, session, reason, request_id):
        identifier(source_id)
        config = configuration(config)
        reason, request_id = text(reason, "reason", 1000), identifier(request_id)
        credential = self._credentials.resolve(source_id, config["credential_ref"], config["auth_mode"])
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._admin_in(conn, session)
            actor = session.actor.actor_id
            old = self._current_in(conn, source_id)
            self._compare_revision(old, expected_revision)
            self._scope_in(conn, config)
            revision = 1 if old is None else old["auth_revision"] + 1
            if old is None:
                conn.execute("INSERT INTO alert_sources VALUES (?,?)", (source_id, revision))
            conn.execute(
                "INSERT INTO alert_source_revisions VALUES (?,?,?,?,?,?,?,?,?)",
                (source_id, revision, canonical(config).decode(), credential.generation,
                 credential.identity_digest, 0, reason, actor, self._clock()),
            )
            conn.execute("UPDATE alert_sources SET current_revision=? WHERE source_id=?", (revision, source_id))
            result = self._view(self._current_in(conn, source_id))
            self._audit.insert_in(conn, actor_id=actor, target_type="alert_source", target_id=source_id,
                                  action="alert_source_configure", reason=reason, before=self._view(old) if old else None,
                                  after=result, result="success", request_id=request_id)
            return result

    @staticmethod
    def _compare_revision(old, value):
        expected_revision(value, creating=old is None)
        if (old is None and value is not None) or (old is not None and value != old["auth_revision"]):
            raise AlertSourceError("revision_conflict", "Source configuration changed")

    def revoke(self, source_id, *, expected_revision, session, reason, request_id):
        identifier(source_id)
        reason, request_id = text(reason, "reason", 1000), identifier(request_id)
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._admin_in(conn, session)
            old = self._current_in(conn, source_id)
            if old is None:
                raise AlertSourceError("source_not_found", "Source not found")
            self._compare_revision(old, expected_revision)
            config = json.loads(old["config_json"])
            config["enabled"] = False
            revision = old["auth_revision"] + 1
            conn.execute("INSERT INTO alert_source_revisions VALUES (?,?,?,?,?,?,?,?,?)",
                         (source_id, revision, canonical(config).decode(), old["credential_generation"],
                          old["credential_digest"], 1, reason, session.actor.actor_id, self._clock()))
            conn.execute("UPDATE alert_sources SET current_revision=? WHERE source_id=?", (revision, source_id))
            result = self._view(self._current_in(conn, source_id))
            self._audit.insert_in(conn, actor_id=session.actor.actor_id, target_type="alert_source", target_id=source_id,
                                  action="alert_source_revoke", reason=reason, before=self._view(old), after=result,
                                  result="success", request_id=request_id)
            return result

    def authenticate(self, source_id, raw_body, headers, request_id):
        identifier(source_id)
        identifier(request_id)
        # Bound size before signature work and parsing.
        from aiops.contracts.alert_sources import MAX_BODY_BYTES
        if type(raw_body) is not bytes or not 0 < len(raw_body) <= MAX_BODY_BYTES:
            raise AlertSourceError("invalid_request", "Invalid body size")
        with self._database.connect() as conn:
            row = self._current_in(conn, source_id)
        if row is None or row["revoked"]:
            raise AlertSourceError("unauthorized", "Source unavailable")
        config = json.loads(row["config_json"])
        if not config["enabled"]:
            raise AlertSourceError("unauthorized", "Source disabled")
        credential = self._credentials.resolve(source_id, config["credential_ref"], config["auth_mode"])
        if credential.generation != row["credential_generation"] or credential.identity_digest != row["credential_digest"]:
            raise AlertSourceError("credential_unavailable", "Credential binding drift")
        lowered = {key.lower(): value for key, value in headers.items()}
        if config["auth_mode"] == "bearer":
            scheme, _, value = lowered.get("authorization", "").partition(" ")
            valid = scheme.lower() == "bearer" and hmac.compare_digest(value.encode(), credential.secret)
        else:
            signature = lowered.get("x-signature") or lowered.get("x-hub-signature-256", "")
            signature = signature.removeprefix("sha256=")
            valid = hmac.compare_digest(signature.encode(), hmac.new(credential.secret, raw_body, hashlib.sha256).hexdigest().encode())
        if not valid:
            raise AlertSourceError("unauthorized", "Source authentication failed")
        signals = normalize_payload(raw_body)
        body_hash, signal_hash, now = hashlib.sha256(raw_body).hexdigest(), normalized_digest(signals), self._clock()
        claims = (source_id, row["auth_revision"], request_id, body_hash, signal_hash, now, credential.identity_digest)
        return VerifiedIngress(source_id, row["auth_revision"], request_id, body_hash, signal_hash, now,
                               signals, credential.identity_digest, (self._seal, claims))

    def proof_in(self, conn, verified_ingress, *, normalized_digest):
        verified = verified_ingress
        if (type(verified) is not VerifiedIngress or verified._seal != (self._seal, verified._claims())
                or normalized_digest != verified.normalized_digest):
            raise AlertSourceError("untrusted_ingress", "Owner-authenticated ingress required")
        row = self._current_in(conn, verified.source_id)
        if (row is None or row["auth_revision"] != verified.auth_revision or row["revoked"]
                or not json.loads(row["config_json"])["enabled"] or row["credential_digest"] != verified._credential_digest):
            raise AlertSourceError("untrusted_ingress", "Source revision is no longer current")
        proof_ref = self._id("alert-proof")
        conn.execute("INSERT INTO alert_source_proofs VALUES (?,?,?,?,?,?,?)",
                     (proof_ref, verified.source_id, verified.auth_revision, verified.request_id,
                      verified.body_digest, verified.normalized_digest, verified.verified_at))
        return self.require_current_in(conn, proof_ref, body_digest=verified.body_digest,
                                       normalized_digest=normalized_digest)

    @staticmethod
    def require_current_in(conn, proof_ref, *, body_digest, normalized_digest):
        row = conn.execute("SELECT * FROM alert_source_proofs WHERE proof_ref=?", (proof_ref,)).fetchone()
        current = AlertSources._current_in(conn, row["source_id"]) if row is not None else None
        if (current is None or row["auth_revision"] != current["auth_revision"] or current["revoked"]
                or not json.loads(current["config_json"])["enabled"]
                or row["body_digest"] != body_digest or row["normalized_digest"] != normalized_digest):
            raise AlertSourceError("untrusted_ingress", "Current source proof with exact digests required")
        return {"proof_ref": proof_ref, "source_id": row["source_id"], "auth_revision": row["auth_revision"],
                "request_id": row["request_id"], "body_digest": row["body_digest"],
                "normalized_digest": row["normalized_digest"], "config": json.loads(current["config_json"])}

    @staticmethod
    def receipt_in(conn, event_id):
        row = conn.execute("SELECT receipt_json FROM alert_source_events WHERE event_id=?", (event_id,)).fetchone()
        return json.loads(row[0]) if row is not None else None

    def record_receipt_in(self, conn, proof, receipt):
        conn.execute("INSERT INTO alert_source_events VALUES (?,?,?,?,?,?)",
                     (receipt["event_id"], proof["source_id"], proof["auth_revision"], proof["proof_ref"],
                      proof["request_id"], canonical(receipt).decode()))
        self._audit.insert_in(conn, actor_id=None, target_type="alert_source", target_id=proof["source_id"],
                              action="alert_source_receive", reason=receipt["disposition"], before=None,
                              after={"event_id": receipt["event_id"], "proof_ref": proof["proof_ref"],
                                     "auth_revision": proof["auth_revision"]}, result="success", request_id=proof["request_id"])
