"""Source owner behavior using real Identity, Catalog and isolated Gateway SQLite."""
import hashlib
import itertools
import json
from types import SimpleNamespace

import pytest

from aiops.contracts.alert_sources import AlertSourceError, normalized_digest, normalize_payload
from apps.aiops_k8s_gateway.alert_source_credentials import AlertSourceCredentials
from apps.aiops_k8s_gateway.alert_sources import AlertSources
from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.incident import IncidentService
from apps.aiops_k8s_gateway.investigation_routing import persist_alert_request_in
from dsh_gateway_fixtures import gateway_state


def source_scene(tmp_path):
    state = gateway_state(tmp_path)
    entries, secrets = [], {}
    for ref, source, mode in (("a1", "a", "bearer"), ("a2", "a", "bearer"), ("b1", "b", "hmac")):
        secret = f"fake-only-{ref}-dedicated-key".encode()
        path = tmp_path / f"{ref}.secret"
        path.write_bytes(secret)
        entries.append(dict(ref=ref, source_id=source, generation=ref, mode=mode,
                            secret_file=str(path), secret_sha256=hashlib.sha256(secret).hexdigest()))
        secrets[ref] = secret
    manifest = tmp_path / "credential-refs.json"
    manifest.write_text(json.dumps(entries))
    credentials = AlertSourceCredentials.from_file(manifest)
    clock = lambda: state.now[0]
    audit = GatewayAudit(state.database, clock=clock)
    sources = AlertSources(state.database, credentials=credentials, catalog=state.catalog,
                           connector_identity=ConnectorIdentity(state.database), clock=clock, audit=audit)
    ids = itertools.count(1)
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database), clock=clock,
                                id_factory=lambda prefix: f"ab-{prefix}-{next(ids)}", alert_sources=sources,
                                persist_alert_request_in=persist_alert_request_in, stabilization_seconds=30, reopen_seconds=120)
    config = dict(adapter="alertmanager", enabled=True, auth_mode="bearer", credential_ref="a1",
                  allowed_cluster_ids=["cluster-test"], allowed_target_ids=[state.target_id])
    return SimpleNamespace(state=state, sources=sources, incidents=incidents, config=config,
                           admin=state.session("admin"), credentials=credentials, entries=entries,
                           secrets=secrets, audit=audit, manifest=manifest)


def configure(scene, source="a", **changes):
    config = {**scene.config, **changes}
    if source == "b":
        config.update(auth_mode="hmac", credential_ref="b1")
    old = scene.sources.get(source)
    return scene.sources.configure(source, expected_revision=old["auth_revision"] if old else None,
                                   config=config, session=scene.admin, reason="test configuration", request_id="configure",)


def body(*, status="firing", start="2026-10-26T00:00:00Z", end=None, fingerprint="fp", workload="checkout", **labels):
    alert = dict(fingerprint=fingerprint, status=status, startsAt=start,
                 labels={"alertname": "HighErrors", "cluster": "cluster-test", "namespace": "shop",
                         "deployment": workload, "severity": "warning", **labels}, annotations=dict(summary="symptom"))
    if status == "resolved" or end is not None:
        alert["endsAt"] = end or "2026-10-26T00:02:00Z"
    return json.dumps({"alerts": [alert]}).encode()


def authenticated(scene, raw=None, *, source="a", request_id="receive"):
    import hmac
    raw = raw or body()
    config = scene.sources.get(source)["config"]
    secret = scene.secrets[config["credential_ref"]]
    headers = ({"Authorization": "Bearer " + secret.decode()} if config["auth_mode"] == "bearer" else
               {"X-Signature": hmac.new(secret, raw, hashlib.sha256).hexdigest()})
    return scene.sources.authenticate(source, raw, headers, request_id)


def receive(scene, raw=None, **kwargs):
    verified = authenticated(scene, raw, **kwargs)
    return scene.incidents.ingest_source(verified.signals, verified_ingress=verified, request_id=verified.request_id)


def counts(scene):
    with scene.state.database.connect() as conn:
        return {table: conn.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in (
            "incidents", "alert_signals", "investigations", "diagnosis_requests", "investigation_events",
            "notification_requests", "alert_signal_heads", "alert_source_events", "alert_source_proofs", "admin_audit")}


def test_source_proof_is_current_and_bound_to_exact_body_and_signal(tmp_path):
    s = source_scene(tmp_path)
    configure(s)
    v = authenticated(s)
    with s.state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        proof = s.sources.proof_in(conn, v, normalized_digest=v.normalized_digest)
        assert proof["source_id"] == "a" and proof["auth_revision"] == 1
        for body_hash, signal_hash in (("0" * 64, v.normalized_digest), (v.body_digest, "0" * 64)):
            with pytest.raises(AlertSourceError, match="exact digests"):
                s.sources.require_current_in(conn, proof["proof_ref"], body_digest=body_hash, normalized_digest=signal_hash)
    for fake in ({"source_id": "a"}, "system:alert_automation", object()):
        with s.state.database.connect() as conn, pytest.raises(AlertSourceError):
            s.sources.proof_in(conn, fake, normalized_digest=v.normalized_digest)
    from dataclasses import replace
    changed = replace(v, normalized_digest=normalized_digest(normalize_payload(body(fingerprint="different"))))
    with s.state.database.connect() as conn, pytest.raises(AlertSourceError):
        s.sources.proof_in(conn, changed, normalized_digest=changed.normalized_digest)
    before = counts(s)
    with pytest.raises(AlertSourceError):
        s.incidents.ingest_source(normalize_payload(body(fingerprint="different")), verified_ingress=v, request_id=v.request_id)
    assert counts(s) == before
    receive(s)
    with s.state.database.connect() as conn:
        assert [r[0] for r in conn.execute("SELECT ingress_verified FROM dsh_investigations")] == [0]
        assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs").fetchone()[0] == 0


def test_rotation_and_revocation_do_not_reset_signal_state(tmp_path):
    s = source_scene(tmp_path)
    configure(s)
    first = receive(s)
    old_verified = authenticated(s)
    before = counts(s)
    configure(s, credential_ref="a2")
    with pytest.raises(AlertSourceError, match="no longer current"):
        s.incidents.ingest_source(old_verified.signals, verified_ingress=old_verified, request_id=old_verified.request_id)
    repeated = receive(s, request_id="rotated")
    assert repeated["receipts"] == first["receipts"]
    after = counts(s)
    for key in ("incidents", "alert_signals", "investigations", "diagnosis_requests", "alert_signal_heads", "alert_source_events"):
        assert after[key] == before[key]
    s.sources.revoke("a", expected_revision=2, session=s.admin, reason="withdraw", request_id="revoke")
    with pytest.raises(AlertSourceError):
        receive(s)
    with s.state.database.connect() as conn, pytest.raises(AlertSourceError):
        receipt = first["receipts"][0]
        s.sources.require_current_in(conn, receipt["proof_ref"], body_digest=old_verified.body_digest,
                                     normalized_digest=old_verified.normalized_digest)
    assert s.sources.get("a")["revoked"] is True


@pytest.mark.parametrize("config_change", [dict(allowed_cluster_ids=["unknown"]), dict(allowed_target_ids=["unknown"]),
                                          dict(credential_ref="missing"), dict(allowed_target_ids=["*"])])
def test_configuration_rejects_unregistered_scope_and_missing_ref(tmp_path, config_change):
    s = source_scene(tmp_path)
    with pytest.raises(AlertSourceError):
        configure(s, **config_change)
    assert s.sources.get("a") is None


@pytest.mark.parametrize("start,end,status", [
    ("2026-10-26T00:00:00", None, "firing"), ("2026-10-26T00:00:00.0000001Z", None, "firing"),
    ("2026-10-26T00:00:00Z", "2026-10-25T23:59:59Z", "resolved"),
    ("2026-10-26T00:00:00Z", "0001-01-01T00:00:00Z", "resolved"),
])
def test_invalid_occurrence_is_rejected_before_reception(tmp_path, start, end, status):
    s = source_scene(tmp_path)
    configure(s)
    before = counts(s)
    with pytest.raises(AlertSourceError):
        receive(s, body(start=start, end=end, status=status))
    assert counts(s) == before


def test_canonical_time_and_fields_have_stable_event_identity():
    left = normalize_payload(body(start="2026-10-26T01:00:00+01:00"))
    right = normalize_payload(body())
    assert normalized_digest(left) == normalized_digest(right)
    assert normalized_digest(normalize_payload(body(end="2026-10-26T00:01:00Z"))) != normalized_digest(right)


def test_receive_scope_disabled_source_and_revoke_audit_failure(tmp_path):
    import sqlite3
    s = source_scene(tmp_path)
    configure(s)
    before = counts(s)
    with pytest.raises(AlertSourceError, match="outside configured clusters"):
        receive(s, body(cluster="another-cluster"))
    assert counts(s) == before
    with s.state.database.connect() as conn:
        conn.execute("""CREATE TRIGGER fail_revoke BEFORE INSERT ON admin_audit
            WHEN NEW.action='alert_source_revoke' BEGIN SELECT RAISE(ABORT,'revoke audit failed'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        s.sources.revoke("a", expected_revision=1, session=s.admin, reason="withdraw", request_id="revoke")
    assert counts(s) == before and s.sources.get("a")["auth_revision"] == 1
    configure(s, enabled=False)
    before = counts(s)
    with pytest.raises(AlertSourceError, match="disabled"):
        receive(s)
    assert counts(s) == before


def test_fabricated_admin_and_invalid_mode_fail_without_configuration(tmp_path):
    from aiops.domain.identity import IdentityError
    s = source_scene(tmp_path)
    with pytest.raises(IdentityError):
        s.sources.configure("a", expected_revision=None, config=s.config, session={"admin": True},
                            reason="forged", request_id="forged-admin")
    with pytest.raises(AlertSourceError):
        configure(s, auth_mode=[])
    assert s.sources.get("a") is None
