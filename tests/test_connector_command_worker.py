from pathlib import Path
import hashlib
import json
import sqlite3

import pytest

from apps.cluster_connector import command_worker
from apps.cluster_connector.command_worker import ConnectorCommandJournal, build_read_envelope


def test_connector_journal_recovers_unreported_terminal_result(tmp_path: Path) -> None:
    path = tmp_path / "connector.db"
    command = {
        "id": "command-1",
        "cluster_id": "cluster-prod",
        "namespace": "payments",
        "action": "get_resource",
        "parameters": {"resource_kind": "pods", "output": "json"},
        "lease_id": "lease-1",
    }
    journal = ConnectorCommandJournal(path)
    journal.accept(command)
    journal.started("command-1")
    journal.terminal("command-1", {"status": "succeeded", "stdout": '{"items":[]}'})

    recovered = ConnectorCommandJournal(path).unreported_results()
    evidenced = ConnectorCommandJournal(path).unreported_results_with_evidence()

    assert recovered == [(command, {"status": "succeeded", "stdout": '{"items":[]}'})]
    assert evidenced[0][2] == {
        "state": "terminal", "command_id": "command-1",
        "result_sha256": hashlib.sha256(
            b'{"status":"succeeded","stdout":"{\\"items\\":[]}"}'
        ).hexdigest(),
        "recorded_at": evidenced[0][2]["recorded_at"],
    }


def test_connector_journal_retries_started_reconciliation_after_restart(tmp_path: Path) -> None:
    path = tmp_path / "connector.db"
    command = {
        "id": "command-reconcile", "cluster_id": "cluster-prod", "namespace": "payments",
        "action": "reconcile_kubernetes_change", "parameters": {"change": {}},
        "lease_id": "lease-1",
    }
    journal = ConnectorCommandJournal(path)
    assert journal.accept(command) == "accepted"
    journal.started("command-reconcile")

    restarted = ConnectorCommandJournal(path)
    assert restarted.accept({**command, "lease_id": "lease-2"}) == "accepted"
    restarted.started("command-reconcile")
    restarted.terminal("command-reconcile", {"status": "succeeded"})
    assert restarted.unreported_result("command-reconcile") == {"status": "succeeded"}


def test_connector_journal_removes_ciphertext_after_terminal_result(tmp_path: Path) -> None:
    path = tmp_path / "connector.db"
    command = {
        "id": "command-sensitive", "cluster_id": "cluster-prod", "namespace": "payments",
        "action": "execute_kubernetes_change", "execution_grant_id": "grant-1",
        "lease_id": "lease-1",
        "parameters": {
            "change": {"target": {"kind": "Secret", "name": "api-key"}},
            "secure_inputs": [{
                "id": "opaque-1", "key_name": "api.token", "placeholder": "opaque",
                "sha256": "a" * 64, "key_fingerprint": "b" * 64,
                "nonce": "nonce-value", "ciphertext": "ciphertext-value",
            }],
        },
    }
    journal = ConnectorCommandJournal(path)
    journal.accept(command)
    journal.started("command-sensitive")
    journal.terminal("command-sensitive", {"status": "succeeded"})

    recovered = journal.unreported_results()[0][0]
    assert recovered["parameters"]["secure_inputs"] == [{  # type: ignore[index]
        "key_name": "api.token", "sha256": "a" * 64,
    }]
    raw = path.read_bytes()
    assert b"ciphertext-value" not in raw and b"nonce-value" not in raw


def test_connector_cleanup_expires_only_acknowledged_journal_and_stale_locks(tmp_path: Path) -> None:
    now = [1_800_000_000.0]
    journal = ConnectorCommandJournal(tmp_path / "connector.db", clock=lambda: now[0])
    command = {
        "id": "command-old",
        "cluster_id": "cluster-prod",
        "namespace": "payments",
        "action": "get_resource",
        "parameters": {"resource_kind": "pods", "output": "json"},
        "lease_id": "lease-old",
    }
    journal.accept(command)
    journal.started("command-old")
    journal.terminal("command-old", {"status": "succeeded"})
    journal.acknowledged("command-old")
    assert journal.acquire_execution_lock("cluster-prod/payments/Deployment/api", "command-old")

    now[0] += 30 * 24 * 60 * 60 + 1
    journal.accept({**command, "id": "command-terminal", "lease_id": "lease-terminal"})
    journal.started("command-terminal")
    journal.terminal("command-terminal", {"status": "succeeded"})
    journal.accept({**command, "id": "command-recent", "lease_id": "lease-recent"})
    journal.started("command-recent")
    journal.terminal("command-recent", {"status": "succeeded"})
    journal.acknowledged("command-recent")

    assert journal.cleanup_expired() == {"journal": 1, "locks": 1}
    assert 'state="acknowledged"} 1' in journal.metrics(now=now[0])
    assert journal.unreported_result("command-terminal") == {"status": "succeeded"}
    journal.accept({**command, "id": "command-new", "lease_id": "lease-new"})
    assert journal.acquire_execution_lock("cluster-prod/payments/Deployment/api", "command-new")


def test_connector_database_forward_migrates_existing_journal(tmp_path: Path) -> None:
    path = tmp_path / "connector.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE command_journal (
                command_id TEXT PRIMARY KEY,
                command_json TEXT NOT NULL CHECK (json_valid(command_json)),
                state TEXT NOT NULL CHECK (state IN ('accepted', 'started', 'terminal', 'acknowledged')),
                result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
                updated_at REAL NOT NULL
            );
            CREATE TABLE execution_locks (
                scope TEXT PRIMARY KEY,
                command_id TEXT NOT NULL UNIQUE,
                acquired_at REAL NOT NULL
            );
            INSERT INTO command_journal VALUES (
                'command-old', '{"id":"command-old"}', 'terminal', '{"status":"succeeded"}', 1
            );
            INSERT INTO execution_locks VALUES ('cluster/ns/Deployment/api', 'command-old', 1);
            """
        )

    journal = ConnectorCommandJournal(path, clock=lambda: 10_000.0)

    assert journal.unreported_result("command-old") == {"status": "succeeded"}
    assert journal.cleanup_expired() == {"journal": 0, "locks": 1}
    with pytest.raises(sqlite3.IntegrityError):
        journal.acquire_execution_lock("cluster/ns/Deployment/missing", "command-missing")


def test_connector_builds_only_typed_read_envelopes() -> None:
    command = {
        "id": "command-1",
        "cluster_id": "cluster-prod",
        "namespace": "payments",
        "action": "get_resource",
        "parameters": {"resource_kind": "pods", "selector": "app=api", "output": "json"},
        "lease_id": "lease-1",
    }
    envelope = build_read_envelope(command)
    assert envelope.argv == (
        "kubectl", "get", "pods", "--selector", "app=api", "--namespace", "payments", "--output", "json"
    )

    with pytest.raises(ValueError, match="unsupported read action"):
        build_read_envelope({**command, "action": "shell", "parameters": {"argv": ["kubectl", "delete", "pods"]}})
    with pytest.raises(ValueError, match="events do not accept"):
        build_read_envelope({**command, "parameters": {"resource_kind": "events", "name": "event-1"}})
    with pytest.raises(ValueError, match="invalid selector"):
        build_read_envelope({**command, "parameters": {"resource_kind": "pods", "selector": ""}})
    with pytest.raises(ValueError, match="unsupported read parameters"):
        build_read_envelope({**command, "parameters": {"resource_kind": ["pods"]}})


def test_read_worker_dispatches_deployment_scope_to_structured_adapter(monkeypatch):
    command = {"id": "read-scope", "action": "get_resource", "cluster_id": "cluster-prod", "namespace": "payments",
               "parameters": {"resource_kind": "deployment_scope", "name": "checkout", "output": "json", "include": ["service"],
                              "service_name": "checkout"}}
    response = {"status": "succeeded", "stdout": '{"kind":"AIOpsDeploymentScopeBundle"}'}
    def read(request, **kwargs):
        assert request == command
        assert kwargs == {"connector_id": "connector-prod", "connector_cluster_id": "cluster-prod", "allowed_namespaces": {"payments"}}
        return response
    monkeypatch.setattr(command_worker, "execute_deployment_scope_command", read)
    assert command_worker.execute_read_command(command, connector_id="connector-prod", cluster_id="cluster-prod",
                                                allowed_namespaces={"payments"}) == response


def test_worker_rejects_plaintext_non_loopback_gateway(tmp_path: Path) -> None:
    assert not command_worker.run_command_cycle(
        "http://gateway.internal",
        connector_id="connector-prod",
        cluster_id="cluster-prod",
        credential="credential",
        allowed_namespaces={"payments"},
        journal=ConnectorCommandJournal(tmp_path / "connector.db"),
        wait_seconds=0,
    )


def test_worker_executes_only_after_gateway_acknowledges_start(tmp_path: Path, monkeypatch) -> None:
    command = {
        "id": "command-1",
        "cluster_id": "cluster-prod",
        "namespace": "payments",
        "action": "get_resource",
        "parameters": {"resource_kind": "pods", "output": "json"},
        "status": "leased",
        "attempt_count": 1,
        "lease_id": "lease-1",
        "lease_expires_at": 200,
        "created_at": 100,
        "result": None,
    }
    calls: list[str] = []
    result_payloads: list[dict[str, object]] = []

    def post(_url, path, payload, _credential, **_kwargs):
        calls.append(path)
        if path.endswith("/poll"):
            return 200, {"command": command}
        if path.endswith("/result"):
            result_payloads.append(payload)
        return 200, {}

    def execute(*_args, **_kwargs):
        calls.append("execute")
        return {
            "status": "succeeded", "stdout": "{}", "stderr": "", "exit_code": 0,
            "truncated": False, "error_code": None, "error_message": None,
        }

    monkeypatch.setattr(command_worker, "_post_json", post)
    monkeypatch.setattr(command_worker, "execute_read_command", execute)
    journal = ConnectorCommandJournal(tmp_path / "connector.db")

    assert command_worker.run_command_cycle(
        "https://gateway.example",
        connector_id="connector-prod",
        cluster_id="cluster-prod",
        credential="credential",
        allowed_namespaces={"payments"},
        journal=journal,
        wait_seconds=0,
    )
    assert calls == [
        "/api/v1/connectors/commands/poll",
        "/api/v1/connectors/commands/command-1/start",
        "execute",
        "/api/v1/connectors/commands/command-1/result",
    ]
    assert journal.unreported_results() == []
    assert result_payloads[0]["journal_evidence"]["state"] == "terminal"  # type: ignore[index]


def test_worker_redacts_sensitive_command_when_gateway_does_not_acknowledge_start(
    tmp_path: Path, monkeypatch,
) -> None:
    path = tmp_path / "connector.db"
    command = {
        "id": "command-sensitive", "cluster_id": "cluster-prod", "namespace": "payments",
        "action": "execute_kubernetes_change", "execution_grant_id": "grant-1",
        "lease_id": "lease-1",
        "parameters": {
            "change": {"target": {"kind": "Secret", "name": "api-key"}},
            "secure_inputs": [{
                "id": "opaque-1", "key_name": "api.token", "placeholder": "opaque",
                "sha256": "a" * 64, "key_fingerprint": "b" * 64,
                "nonce": "nonce-value", "ciphertext": "ciphertext-value",
            }],
        },
    }
    calls: list[str] = []

    def post(_url, request_path, _payload, _credential, **_kwargs):
        calls.append(request_path)
        if request_path.endswith("/poll"):
            return 200, {"command": command}
        return 400, {"error": {"code": "command_lease_expired"}}

    monkeypatch.setattr(command_worker, "_post_json", post)
    journal = ConnectorCommandJournal(path)

    assert not command_worker.run_command_cycle(
        "https://gateway.example",
        connector_id="connector-prod",
        cluster_id="cluster-prod",
        credential="credential",
        allowed_namespaces={"payments"},
        journal=journal,
        wait_seconds=0,
        change_executor=lambda *_args, **_kwargs: pytest.fail("change must not execute"),
    )
    with sqlite3.connect(path) as conn:
        row = conn.execute(
            "SELECT state, command_json FROM command_journal WHERE command_id = 'command-sensitive'"
        ).fetchone()
    assert row is not None and row[0] == "accepted"
    assert json.loads(row[1])["parameters"]["secure_inputs"] == [{
        "key_name": "api.token", "sha256": "a" * 64,
    }]
    raw = path.read_bytes()
    assert b"ciphertext-value" not in raw and b"nonce-value" not in raw
    assert calls == [
        "/api/v1/connectors/commands/poll",
        "/api/v1/connectors/commands/command-sensitive/start",
    ]


@pytest.mark.parametrize("action", ["execute_kubernetes_change", "execute_governed_action"])
@pytest.mark.parametrize("grant", [None, "", " ", 42])
def test_mutation_journal_requires_nonempty_grant(tmp_path, action, grant):
    journal = ConnectorCommandJournal(tmp_path / "connector.db")
    with pytest.raises(ValueError, match="grant"):
        journal.accept({"id": "bad", "action": action, "execution_grant_id": grant})


@pytest.mark.parametrize("action", ["execute_kubernetes_change", "execute_governed_action"])
def test_mutation_journal_rejects_conflicting_command_payload(tmp_path, action):
    journal = ConnectorCommandJournal(tmp_path / "connector.db")
    command = {"id": "first", "action": action, "execution_grant_id": "one", "action_hash": "a" * 64}
    assert journal.accept(command) == "accepted"
    assert journal.accept(command) == "accepted"
    with pytest.raises(ValueError, match="conflict"):
        journal.accept({**command, "action_hash": "b" * 64})
    assert journal.accept({**command, "id": "other"}) == "duplicate_grant"
    restarted = ConnectorCommandJournal(journal.db_path)
    restarted.started("first")
    assert restarted.accept(command) == "already_started"


def _governed_worker_scene(tmp_path, monkeypatch, *, ack=True, result_status=200, client=None):
    # The production adapter runs against an independent synthetic API server.
    from types import SimpleNamespace

    from test_connector_governed_action import SyntheticKubernetes, governed_command

    from apps.cluster_connector.governed_action_adapter import (
        execute_governed_action_command,
    )

    client = client or SyntheticKubernetes()
    command = governed_command()
    journal = ConnectorCommandJournal(tmp_path / "connector.db", clock=lambda: client.now)
    scene = SimpleNamespace(client=client, command=command, journal=journal, ack=ack,
                            result_status=result_status, reports=[], requests=[], executors=0)

    def post(_url, path, payload, _credential, **_kwargs):
        scene.requests.append(path)
        if path.endswith("/poll"):
            return 200, {"command": scene.command}
        if path.endswith("/start"):
            assert scene.journal.unreported_results() == []
            with sqlite3.connect(journal.db_path) as conn:
                assert conn.execute("SELECT state FROM command_journal WHERE command_id=?", (scene.command["id"],)).fetchone()[0] == "accepted"
            return (200, {"id": scene.command["id"], "status": "started", "acknowledged": True}) if scene.ack is True else scene.ack
        if path.endswith("/result"):
            assert journal.unreported_result(payload["journal_evidence"]["command_id"]) == payload["result"]
            assert payload["journal_evidence"] == {
                "state": "terminal", "command_id": scene.command["id"],
                "result_sha256": hashlib.sha256(json.dumps(payload["result"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                "recorded_at": payload["journal_evidence"]["recorded_at"]}
            scene.reports.append(payload)
            return scene.result_status, {}
        pytest.fail(path)

    def adapter(command, **kwargs):
        scene.executors += 1
        with sqlite3.connect(journal.db_path) as conn:
            assert conn.execute("SELECT state FROM command_journal WHERE command_id=?", (command["id"],)).fetchone()[0] == "started"
            assert conn.execute("SELECT scope FROM execution_locks WHERE command_id=?", (command["id"],)).fetchone()[0] == "cluster/payments/apps/v1/Deployment/checkout"
        return execute_governed_action_command(command, client_factory=lambda: client, sleeper=client.sleep, **kwargs)

    def cycle():
        return command_worker.run_command_cycle(
            "https://gateway.example", connector_id="connector", cluster_id="cluster",
            credential="offline-only", allowed_namespaces={"payments"}, journal=scene.journal,
            wait_seconds=0, clock=lambda: client.now, governed_executor=adapter)
    scene.cycle = cycle
    monkeypatch.setattr(command_worker, "_post_json", post)
    return scene


def test_governed_worker_formal_dispatch_durable_result_and_restart(tmp_path, monkeypatch):
    scene = _governed_worker_scene(tmp_path, monkeypatch, result_status=0)
    assert scene.cycle()
    assert scene.client.effects == 1 and scene.executors == 1
    receipt = scene.reports[0]
    assert receipt["result"]["status"] == "succeeded"
    scene.journal = ConnectorCommandJournal(scene.journal.db_path, clock=lambda: scene.client.now)
    scene.result_status = 200
    assert not scene.cycle()
    assert scene.client.effects == scene.executors == 1
    assert scene.reports == [receipt, receipt]
    assert scene.journal.unreported_results() == []
    assert len([p for p in scene.requests if p.endswith("/start")]) == 1


@pytest.mark.parametrize("ack", [(0, {}), (403, {}), (200, {}), (200, {"id": "other", "status": "started", "acknowledged": True}),
                                 (200, {"id": "command-1", "status": "started", "acknowledged": False})])
def test_governed_worker_never_executes_without_formal_start_ack(tmp_path, monkeypatch, ack):
    scene = _governed_worker_scene(tmp_path, monkeypatch, ack=ack)
    assert not scene.cycle()
    assert scene.client.effects == scene.executors == 0 and not scene.reports
    assert not scene.client.patches


def test_governed_worker_started_unknown_is_not_reexecuted_after_restart(tmp_path, monkeypatch):
    from test_connector_governed_action import SyntheticKubernetes
    scene = _governed_worker_scene(tmp_path, monkeypatch, client=SyntheticKubernetes(write_error=TimeoutError("lost response")))
    assert scene.cycle()
    assert scene.executors == 1 and not scene.reports
    assert scene.journal.unreported_results() == []
    path = scene.journal.db_path
    scene.journal = ConnectorCommandJournal(path, clock=lambda: scene.client.now)
    assert not scene.cycle()
    assert scene.executors == 1 and not scene.reports
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT state,result_json FROM command_journal").fetchone() == ("started", None)
        assert conn.execute("SELECT count(*) FROM execution_locks").fetchone()[0] == 1


@pytest.mark.parametrize("phase_started_first", [True, False])
def test_governed_and_phase_share_exact_deployment_scope_lock(tmp_path, monkeypatch, phase_started_first):
    scene = _governed_worker_scene(tmp_path, monkeypatch, result_status=0)
    phase = {"id": "phase", "action": "execute_kubernetes_change", "execution_grant_id": "phase-grant"}
    scene.journal.accept(phase)
    scene.journal.started("phase")
    scope = "cluster/payments/apps/v1/Deployment/checkout"
    if phase_started_first:
        assert scene.journal.acquire_execution_lock(scope, "phase")
        assert scene.cycle()
        assert scene.executors == scene.client.effects == 0
        assert scene.reports[0]["result"]["status"] == "rejected"
        assert scene.journal.acquire_execution_lock(scope, "phase")
    else:
        from test_connector_governed_action import SyntheticKubernetes
        scene.client.write_error = TimeoutError("lost response")
        assert isinstance(scene.client, SyntheticKubernetes)
        assert scene.cycle()
        assert not scene.journal.acquire_execution_lock(scope, "phase")
        assert not scene.reports


@pytest.mark.parametrize("first_action", ["execute_kubernetes_change", "execute_governed_action"])
def test_journal_same_grant_cannot_switch_command_or_mutation_owner(tmp_path, first_action):
    journal = ConnectorCommandJournal(tmp_path / "connector.db")
    command = {"id": "first", "action": first_action, "execution_grant_id": "one", "action_hash": "a" * 64}
    assert journal.accept(command) == "accepted"
    other_action = "execute_governed_action" if first_action == "execute_kubernetes_change" else "execute_kubernetes_change"
    assert journal.accept({**command, "id": "other", "action": other_action}) == "duplicate_grant"
    restarted = ConnectorCommandJournal(journal.db_path)
    assert restarted.accept({**command, "id": "third"}) == "duplicate_grant"


def test_governed_worker_same_grant_new_command_is_rejected(tmp_path, monkeypatch):
    scene = _governed_worker_scene(tmp_path, monkeypatch)
    assert scene.cycle()
    scene.command = {**scene.command, "id": "other-command", "lease_id": "other-lease"}
    # The synthetic transport acknowledges the actual polled command.
    assert scene.cycle()
    assert scene.executors == scene.client.effects == 1
    assert scene.reports[-1]["result"]["error_code"] == "execution_grant_reused"


def test_governed_worker_invalid_grant_never_requests_start(tmp_path, monkeypatch):
    scene = _governed_worker_scene(tmp_path, monkeypatch)
    scene.command["execution_grant_id"] = ""
    assert not scene.cycle()
    assert scene.requests == ["/api/v1/connectors/commands/poll"]
    assert scene.client.effects == scene.executors == 0


def test_governed_worker_terminal_persistence_failure_never_reports_or_replays(tmp_path, monkeypatch):
    scene = _governed_worker_scene(tmp_path, monkeypatch)

    def disk_failure(*_args):
        raise sqlite3.OperationalError("synthetic full disk")

    monkeypatch.setattr(scene.journal, "terminal", disk_failure)
    with pytest.raises(sqlite3.OperationalError, match="full disk"):
        scene.cycle()
    assert scene.client.effects == 1 and scene.reports == []
    scene.journal = ConnectorCommandJournal(scene.journal.db_path, clock=lambda: scene.client.now)
    assert not scene.cycle()
    assert scene.client.effects == 1 and scene.reports == []
    assert scene.journal.unreported_results() == []


def test_governed_worker_post_check_failed_uses_formal_terminal_result(tmp_path, monkeypatch):
    from test_connector_governed_action import SyntheticKubernetes
    scene = _governed_worker_scene(tmp_path, monkeypatch, client=SyntheticKubernetes(settle=False))
    assert scene.cycle()
    result = scene.reports[0]["result"]
    assert (result["status"], result["error_code"]) == ("failed", "post_check_failed")
    assert result["execution"]["target"]["uid"] == "uid-1"
    assert scene.client.effects == 1
    assert not scene.cycle()
    assert scene.client.effects == 1


@pytest.mark.parametrize("action", ["execute_kubernetes_change", "execute_governed_action"])
def test_mutation_journal_serializes_concurrent_grant_claims(tmp_path, action):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    path = tmp_path / "connector.db"
    journals = [ConnectorCommandJournal(path), ConnectorCommandJournal(path)]
    barrier = Barrier(2)

    def accept(index):
        barrier.wait(timeout=5)
        return journals[index].accept({"id": f"command-{index}", "action": action, "execution_grant_id": "grant-shared"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(accept, (0, 1)))
    assert sorted(outcomes) == ["accepted", "duplicate_grant"]
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM command_journal WHERE execution_grant_id='grant-shared'").fetchone()[0] == 1


def test_mutation_journal_preserves_redacted_unstarted_phase_delivery(tmp_path):
    journal = ConnectorCommandJournal(tmp_path / "connector.db")
    command = {"id": "phase", "action": "execute_kubernetes_change", "execution_grant_id": "grant-1", "lease_id": "lease-1",
               "parameters": {"change": {}, "secure_inputs": [{"key_name": "key", "sha256": "a" * 64, "ciphertext": "sealed", "nonce": "nonce"}]}}
    assert journal.accept(command) == "accepted"
    journal.redact_accepted("phase")
    assert journal.accept({**command, "lease_id": "lease-2"}) == "accepted"
    journal.started("phase")
    with pytest.raises(ValueError, match="conflict"):
        journal.accept({**command, "action_hash": "changed"})
    assert journal.accept(command) == "already_started"


@pytest.mark.parametrize("unknown", [False, True])
def test_same_command_concurrent_workers_have_one_execution_owner(tmp_path, monkeypatch, unknown):
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
    from copy import deepcopy
    from threading import Barrier, Event, Lock

    from test_connector_governed_action import SyntheticKubernetes, governed_command

    from apps.cluster_connector.governed_action_adapter import (
        execute_governed_action_command,
    )

    client = SyntheticKubernetes(write_error=TimeoutError("lost write ack") if unknown else None)
    command = governed_command()
    journals = [ConnectorCommandJournal(tmp_path / "connector.db", clock=lambda: client.now) for _ in range(2)]
    starts, release, entered, mutex = Barrier(2), Event(), Event(), Lock()
    calls, reports = [], []

    def post(_url, path, payload, _credential, **_kwargs):
        if path.endswith("/poll"):
            return 200, {"command": deepcopy(command)}
        if path.endswith("/start"):
            starts.wait(timeout=5)
            return 200, {"id": command["id"], "status": "started", "acknowledged": True}
        reports.append(payload)
        return 0, {}

    def adapter(cmd, **kwargs):
        with mutex:
            first = not calls
            calls.append(cmd["id"])
        if first:
            entered.set()
            assert release.wait(timeout=5)
        return execute_governed_action_command(cmd, client_factory=lambda: client, sleeper=client.sleep, **kwargs)

    def cycle(journal):
        return command_worker.run_command_cycle(
            "https://synthetic.invalid", connector_id="connector", cluster_id="cluster",
            credential="synthetic", allowed_namespaces={"payments"}, journal=journal,
            wait_seconds=0, clock=lambda: client.now, governed_executor=adapter)

    monkeypatch.setattr(command_worker, "_post_json", post)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(cycle, journal) for journal in journals]
        try:
            assert entered.wait(timeout=5)
            completed, _ = wait(futures, timeout=5, return_when=FIRST_COMPLETED)
            assert completed, "the contender must exit while the execution owner is still running"
            with sqlite3.connect(journals[0].db_path) as conn:
                held = conn.execute("SELECT state,result_json FROM command_journal").fetchone()
            reports_while_held = list(reports)
        finally:
            release.set()
        outcomes = []
        for future in futures:
            try:
                outcomes.append(future.result(timeout=5))
            except ValueError as exc:
                outcomes.append(str(exc))
    assert calls == [command["id"]], {"adapter_calls": len(calls), "effects": client.effects, "outcomes": outcomes}
    assert sorted(outcomes) == [False, True]
    assert held == ("started", None) and reports_while_held == []
    assert client.effects == (0 if unknown else 1)
    with sqlite3.connect(journals[0].db_path) as conn:
        state, result = conn.execute("SELECT state,result_json FROM command_journal").fetchone()
    assert state == ("started" if unknown else "terminal")
    assert (result is None) is unknown
    assert len(reports) == (0 if unknown else 1)


@pytest.mark.parametrize("restart", [False, True])
def test_redelivery_cannot_change_initial_created_at_deadline(tmp_path, monkeypatch, restart):
    from test_connector_governed_action import SyntheticKubernetes

    scene = _governed_worker_scene(tmp_path, monkeypatch, ack=(0, {}), client=SyntheticKubernetes(settle=False))
    assert not scene.cycle()
    if restart:
        scene.journal = ConnectorCommandJournal(scene.journal.db_path, clock=lambda: scene.client.now)
    scene.command = {**scene.command, "created_at": 150.0}
    scene.client.now, scene.ack = 150.0, True
    assert not scene.cycle()
    assert scene.executors == scene.client.effects == 0 and not scene.reports
    with sqlite3.connect(scene.journal.db_path) as conn:
        stored, state = conn.execute("SELECT command_json,state FROM command_journal").fetchone()
    assert json.loads(stored)["created_at"] == 100.0 and state == "accepted"
    # An unchanged retransmission may proceed, using the first durable bound.
    scene.command = {**scene.command, "created_at": 100.0}
    assert scene.cycle()
    assert scene.client.now == 400.0 and scene.client.effects == 1
    assert scene.reports[0]["result"]["error_code"] == "post_check_failed"


@pytest.mark.parametrize("action", ["execute_kubernetes_change", "execute_governed_action"])
def test_mutation_started_is_a_single_durable_execution_claim(tmp_path, action):
    path = tmp_path / "connector.db"
    journal = ConnectorCommandJournal(path)
    journal.accept({"id": "one", "action": action, "execution_grant_id": "grant"})
    assert journal.started("one") is True
    restarted = ConnectorCommandJournal(path)
    assert restarted.started("one") is False
    assert restarted.unreported_results() == []


def test_missing_ack_contender_cannot_redact_another_execution_owner(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from copy import deepcopy
    from threading import Barrier, Event

    from test_connector_governed_action import SyntheticKubernetes, governed_command

    from apps.cluster_connector.governed_action_adapter import (
        execute_governed_action_command,
    )

    command, client = governed_command(), SyntheticKubernetes()
    journals = [ConnectorCommandJournal(tmp_path / "connector.db", clock=lambda: client.now) for _ in range(2)]
    starts, executing, released = Barrier(2), Event(), Event()
    calls, reports = [], []

    def post(_url, path, payload, _credential, **_kwargs):
        if path.endswith("/poll"):
            return 200, {"command": deepcopy(command)}
        if path.endswith("/start"):
            starts.wait(timeout=5)
            if payload["connector_id"] == "loser":
                assert executing.wait(timeout=5)
                return 0, {}
            return 200, {"id": command["id"], "status": "started", "acknowledged": True}
        reports.append(payload)
        return 0, {}

    def adapter(cmd, **kwargs):
        calls.append(cmd["id"])
        executing.set()
        assert released.wait(timeout=5)
        return execute_governed_action_command(cmd, client_factory=lambda: client, sleeper=client.sleep, **kwargs)

    def cycle(index):
        return command_worker.run_command_cycle(
            "https://synthetic.invalid", connector_id="owner" if index == 0 else "loser", cluster_id="cluster",
            credential="synthetic", allowed_namespaces={"payments"}, journal=journals[index],
            wait_seconds=0, clock=lambda: client.now, governed_executor=adapter)

    monkeypatch.setattr(command_worker, "_post_json", post)
    with ThreadPoolExecutor(max_workers=2) as pool:
        owner, loser = pool.submit(cycle, 0), pool.submit(cycle, 1)
        try:
            assert loser.result(timeout=5) is False
            with sqlite3.connect(journals[0].db_path) as conn:
                assert conn.execute("SELECT state,result_json FROM command_journal").fetchone() == ("started", None)
            assert not reports
        finally:
            released.set()
        assert owner.result(timeout=5) is True
    assert calls == [command["id"]] and client.effects == 1 and len(reports) == 1
