"""Frozen source principals through real Source/Catalog/authorization owners."""
import sqlite3

import pytest

from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from dsh_investigation_fixtures import setup, ingest, query_count
from test_gateway_alert_sources import source_scene, configure, receive, body


def test_original_trigger_cannot_be_replaced_by_another_source_or_rotation(tmp_path):
    scene = source_scene(tmp_path)
    configure(scene)
    first = receive(scene)["receipts"][0]
    with scene.state.database.connect() as conn:
        inv = conn.execute("SELECT id FROM investigations").fetchone()[0]
    scope = scene.state.authorization.authorize_alert_read(inv, request_id="initial")
    assert scope.actor_id.startswith("alert:") and scope.deployment_target_id == scene.state.target_id
    configure(scene, source="b")
    receive(scene, source="b")
    with scene.state.database.connect() as conn:
        principal = dict(conn.execute("SELECT * FROM investigation_principals").fetchone())
        assert principal["trigger_event_id"] == first["event_id"] and principal["source_id"] == "a"
    configure(scene, credential_ref="a2")
    receive(scene, request_id="rotated")
    with pytest.raises(ResourceReadError) as error:
        scene.state.authorization.authorize_alert_read(inv, request_id="rotated-read")
    assert error.value.code == "untrusted_ingress"
    with scene.state.database.connect() as conn:
        assert dict(conn.execute("SELECT * FROM investigation_principals").fetchone()) == principal
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE investigation_principals SET source_id='b'")


@pytest.mark.parametrize("change", ["revoke", "binding", "environment", "type", "retire"])
def test_source_and_entire_frozen_resource_are_rechecked_before_reads(tmp_path, monkeypatch, change):
    state, incidents, core, runtime = setup(tmp_path)
    _, inv = ingest(incidents, monkeypatch)
    if change == "revoke":
        incidents.test_sources.revoke("test-source", expected_revision=1, session=state.session("admin"),
                                     reason="withdraw", request_id="withdraw")
    else:
        with state.database.connect() as conn:
            if change == "binding":
                conn.execute("UPDATE resource_bindings SET revision=revision+1")
            elif change == "environment":
                conn.execute("UPDATE clusters SET environment=CASE environment WHEN 'prod' THEN 'test' ELSE 'prod' END")
            elif change == "retire":
                conn.execute("UPDATE deployment_targets SET retired_at=?", (state.now[0],))
            else:
                conn.execute("INSERT INTO resource_type_events (type_revision,seq,state,reason,actor_id,fresh_auth_ref,created_at) "
                             "SELECT 'k8s.deployment@1',MAX(seq)+1,'disabled','test','setup','test-auth',? FROM resource_type_events",
                             (state.now[0],))
    core.reconcile_due()
    assert query_count(state) == len(runtime.inputs) == 0


@pytest.mark.parametrize("stage", ["delivery", "publication"])
def test_source_revoke_withholds_delivery_and_publication(tmp_path, monkeypatch, stage):
    state, incidents, core, runtime = setup(tmp_path)
    _, inv = ingest(incidents, monkeypatch)
    admin = state.session("admin")

    def revoke():
        incidents.test_sources.revoke("test-source", expected_revision=1, session=admin,
                                     reason="withdraw", request_id="withdraw")

    if stage == "delivery":
        def finish(command):
            result = state.finish_read(command)
            revoke()
            return result
        core.reads = ResourceReads(state.database, state.authorization, state.commands,
                                  clock=lambda: state.now[0], wait_for_result=finish)
    core.reconcile_due()
    if stage == "publication":
        revoke()
    output = core.analysis(state.session(), inv, request_id="read")
    assert not output["result_projected"]
    assert len(runtime.inputs) == (1 if stage == "publication" else 0)
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM investigation_judgments").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM recommended_actions").fetchone()[0] == 0


def test_trigger_binding_failure_rolls_back_entire_reception(tmp_path):
    scene = source_scene(tmp_path)
    configure(scene)
    with scene.state.database.connect() as conn:
        conn.execute("CREATE TRIGGER reject_principal BEFORE INSERT ON investigation_principals "
                     "BEGIN SELECT RAISE(ABORT,'principal write failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match="principal write failed"):
        receive(scene)
    with scene.state.database.connect() as conn:
        for table in ("incidents", "investigations", "dsh_investigations", "alert_source_events", "alert_source_proofs"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_real_reopen_changes_cycle_once_without_replacing_old_investigation(tmp_path):
    scene = source_scene(tmp_path)
    configure(scene)
    first = receive(scene)["receipts"][0]
    incident_id = first["incident_id"]

    def cycles():
        with scene.state.database.connect() as conn:
            return (conn.execute("SELECT cycle_id FROM incidents WHERE id=?", (incident_id,)).fetchone()[0],
                    [row[0] for row in conn.execute("SELECT cycle_id FROM investigations")])

    assert cycles() == (1, [1])
    receive(scene, body(severity="critical"))
    receive(scene, body(status="resolved"))
    assert cycles() == (1, [1])
    scene.state.now[0] += 10
    receive(scene, body(start="2026-10-26T00:03:00Z"))  # cancels stabilization
    assert cycles() == (1, [1])
    receive(scene, body(start="2026-10-26T00:03:00Z", status="resolved", end="2026-10-26T00:04:00Z"))
    scene.state.now[0] += 31
    scene.incidents.reconcile_due()
    receive(scene, body(start="2026-10-26T00:05:00Z"))
    receive(scene, body(start="2026-10-26T00:05:00Z"))
    receive(scene, body(start="2026-10-26T00:03:00Z", status="resolved", end="2026-10-26T00:04:00Z"))
    assert cycles() == (2, [1])
    with scene.state.database.connect() as conn:
        inv = conn.execute("SELECT id FROM investigations").fetchone()[0]
    with pytest.raises(ResourceReadError) as error:
        scene.state.authorization.authorize_alert_read(inv, request_id="old-cycle")
    assert error.value.code == "scope_changed"
