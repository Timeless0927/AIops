"""从固定 c82aabb 生成 v69 K8s 兼容性样本；测试不调用此生成器。"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from unittest.mock import patch
import uuid


SOURCE_COMMIT = "c82aabb"
NOW = 1792972800.0


def projection(value):
    from aiops.contracts.dsh import canonical_json

    encoded = canonical_json(value)
    return {"value": value, "types": {key: type(item).__name__ for key, item in value.items()},
            "canonical_utf8": encoded.decode("utf-8"), "sha256": hashlib.sha256(encoded).hexdigest()}


def generate(source: Path, work: Path, output: Path) -> None:
    # Only the archived source supplies production code and historical test seams.
    sys.path[:0] = [str(source), str(source / "tests")]
    serial = itertools.count(1)
    connect = sqlite3.connect

    def fixed_connection(*args, **kwargs):
        conn = connect(*args, **kwargs)

        def fixed_strftime(format_, value):
            assert (format_, value) == ("%s", "now")
            return str(int(NOW))

        conn.create_function("strftime", 2, fixed_strftime)
        return conn

    with patch("time.time", return_value=NOW), patch("uuid.uuid4", side_effect=lambda: uuid.UUID(int=next(serial))), \
            patch("sqlite3.connect", side_effect=fixed_connection):
        from apps.aiops_k8s_gateway import main  # noqa: F401 - register v1..69, never start it
        from apps.aiops_k8s_gateway import identity_administration
        from apps.aiops_k8s_gateway.alert_ingress import verified_ingress
        from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
        from apps.aiops_k8s_gateway.incident import AlertSignal, IncidentService
        from apps.aiops_k8s_gateway.investigation_routing import persist_alert_request_in
        from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation
        from apps.aiops_k8s_gateway.resource_reads import ResourceReads
        from dsh_gateway_fixtures import deployment, gateway_state
        from test_gateway_dsh_chat import module, start

        # No usable passwords in the archived SQL; authorization uses issued local sessions.
        with patch.object(identity_administration, "hash_password", return_value=None):
            state = gateway_state(work)
        session = state.session()
        catalog, db = state.catalog, state.database
        observations = [DiscoveryObservation(namespace="shop", workload_kind="Deployment", workload_name=name)
                        for name in ("checkout", "checkout-stale")]
        stale_candidate = catalog.refresh_discovery("cluster-test", observations)[1]
        stale_binding = catalog.confirm_binding(candidate_id=stale_candidate["id"], service_id=state.service_id,
                                                actor_id="setup", reason="fixed fixture", request_id="stale-binding")
        incidents = IncidentService(db, catalog, ConnectorIdentity(db), clock=lambda: NOW,
                                    persist_alert_request_in=persist_alert_request_in)
        read_data = deployment()
        state.reads = ResourceReads(db, catalog, state.commands, state.enrollments, clock=lambda: NOW,
                                    wait_for_result=lambda command_id: state.finish_read(command_id, data=read_data))
        core, chats, _ = module(state)
        samples = {}
        for name, target_id in (("live", state.target_id), ("stale-rebind", stale_binding["deployment_target_id"])):
            with db.connect() as conn:
                frozen = projection(catalog.read_target_in(conn, target_id))
            read_data["metadata"]["name"] = frozen["value"]["workload_name"]
            chat = chats.create(session.actor.actor_id, idempotency_key=name, engine="dsh")
            core.submit_input(session, chat["id"], start(target_id, key=name), request_id=f"fixture-{name}")
            incidents.ingest(AlertSignal(fingerprint=name, alertname="DeploymentUnavailable", status="firing",
                severity="medium", cluster_id="cluster-test", namespace="shop", workload_kind="Deployment",
                workload_name=frozen["value"]["workload_name"]), trusted_ingress=verified_ingress())
            with db.connect() as conn:
                investigation_id = conn.execute("SELECT i.id FROM investigations i JOIN incidents inc ON inc.id=i.incident_id "
                    "WHERE inc.deployment_target_id=?", (target_id,)).fetchone()[0]
            samples[name] = {"target_id": target_id, "chat_id": chat["id"], "investigation_id": investigation_id,
                             "frozen": frozen}

        def create(collection, payload):
            return state.identities.mutate(collection=collection, target_id=None, payload=payload,
                actor_id="setup", reason="same User owns both Teams", action=f"{collection}_create", request_id="rebind")[1]

        team = create("teams", {"name": "替代责任团队", "description": ""})
        create("team-memberships", {"user_id": session.actor.actor_id, "team_id": team["id"]})
        create("role-bindings", {"user_id": session.actor.actor_id, "role": "sre", "scope_type": "team", "scope_id": team["id"]})
        service = catalog.create_service(team_id=team["id"], name="Checkout replacement", description="",
                                         actor_id="setup", reason="fixed fixture", request_id="rebind-service")
        catalog.correct_binding(binding_id=stale_binding["id"], service_id=service["id"], actor_id="setup",
                                reason="stale-rebind fixture", request_id="rebind")
        for name, sample in samples.items():
            with db.connect() as conn:
                sample["current"] = projection(catalog.read_target_in(conn, sample["target_id"]))
            try:
                core.analysis(session, sample["chat_id"], request_id=f"before-{name}")
                chat_outcome = "authorized"
            except Exception as exc:
                chat_outcome = getattr(exc, "code", type(exc).__name__)
            try:
                with db.connect() as conn:
                    state.reads.authorize_alert_read_in(conn, sample["investigation_id"])
                alert_outcome = "authorized"
            except Exception as exc:
                alert_outcome = getattr(exc, "code", type(exc).__name__)
            assert chat_outcome == alert_outcome == ("authorized" if name == "live" else "scope_changed")
            sample.update(chat_outcome=chat_outcome, alert_outcome=alert_outcome)
        with db.connect() as conn:
            assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 69
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            conn.execute("UPDATE schema_migrations SET applied_at=?", (NOW,))
            conn.commit()
            sql = "\n".join(conn.iterdump()) + "\n"
        expected = {"source_commit": SOURCE_COMMIT, "schema_version": 69, "now": NOW,
                    "actor_id": session.actor.actor_id, "username": session.actor.username, "samples": samples}
        output.mkdir(parents=True, exist_ok=True)
        (output / "catalog.sql").write_text(sql, encoding="utf-8")
        (output / "expected.json").write_text(json.dumps(expected, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(__file__).parent)
    parser.add_argument("--source", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--work", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.source:
        generate(args.source, args.work, args.output)
        return
    repo = Path(__file__).resolve().parents[3]
    with tempfile.TemporaryDirectory(prefix="g1-k8s-v69-", dir="/tmp") as temporary:
        root = Path(temporary)
        archive = root / "source.tar"
        subprocess.run(["git", "archive", SOURCE_COMMIT, "--output", str(archive)], cwd=repo, check=True)
        source = root / "source"
        source.mkdir()
        with tarfile.open(archive) as bundle:
            bundle.extractall(source, filter="data")
        subprocess.run([sys.executable, str(Path(__file__).resolve()), "--source", str(source),
                        "--work", str(root / "database"), "--output", str(args.output.resolve())],
                       cwd=source, check=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0"})


if __name__ == "__main__":
    main()
