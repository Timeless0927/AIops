"""具名可选 Secret 的离线 Recovery 保护；oracle 不引用生产清单。"""
from __future__ import annotations

import copy
import hashlib
import json
from functools import partial

import pytest

from aiops.acceptance.command import CommandResult
from aiops.acceptance.ledger import GateFailed
from aiops.acceptance.recovery import RecoveryGateRunner, load_recovery_scope
from aiops.acceptance.recovery_adapters import KubernetesRecoveryAdapter
from tests import pilot_acceptance_recovery_support as recovery_support
from tests.pilot_acceptance_recovery_support import attest_recovery, recovery_ledger
from tests.test_pilot_acceptance_recovery import (
    FakeRecoveryAdapter,
    KubeCommands,
    PodDeleter,
    PublicProbe,
)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(recovery_support, "create_evidence", partial(
        recovery_support.create_evidence, now=lambda: "2026-07-01T00:00:00Z",
    ))


REQUIRED = (
    "aiops-change-encryption", "aiops-connector-secret", "aiops-model-encryption",
    "aiops-notification-encryption", "aiops-runtime-secret", "aiops-mcp-encryption",
    "aiops-gateway-dsh-signing", "aiops-dsh-runtime-tls", "aiops-dsh-model-provider",
)
OPTIONAL = (
    "aiops-dsh-tool-callback-signing", "aiops-gateway-tool-callback-tls",
    "aiops-gateway-tls",
)


def secret_proof(name):
    return {
        "uid": f"uid-{name}", "resource_version": "41",
        "key_inventory_sha256": hashlib.sha256(b'["test-key"]').hexdigest(),
        "value_sha256": hashlib.sha256(b'{"test-key":"b25seS1maXh0dXJl"}').hexdigest(),
    }


class OptionalSecretState(FakeRecoveryAdapter):
    """复用公开行为fixture，仅控制保护对象，不复制Runner或其操作矩阵。"""

    def __init__(self, present=()):
        super().__init__()
        self.secrets = {name: secret_proof(name) for name in (*REQUIRED, *present)}
        self.result_change = None

    def snapshot(self, scope):
        value = super().snapshot(scope)
        value["protected_resources"] = copy.deepcopy(self.secrets)
        return value

    def delete_current_pod(self, target, *, scope, pod_uid, operation_id):
        result = super().delete_current_pod(
            target, scope=scope, pod_uid=pod_uid, operation_id=operation_id,
        )
        if self.result_change:
            stage, change = self.result_change
            change(result[stage]["protected_resources"])
        return result


def complete_gate(runner, evidence, gate):
    paused = getattr(runner, f"run_{gate.lower()}")()
    attest_recovery(evidence, gate, paused["review_sha256"])
    return getattr(runner, f"resume_{gate.lower()}")()


@pytest.mark.parametrize("present", [(), OPTIONAL[:2], OPTIONAL])
def test_optional_presence_is_reviewed_and_preserved_through_r01_r02(tmp_path, present):
    evidence = recovery_ledger(tmp_path, "R01")
    adapter = OptionalSecretState(present)
    runner = RecoveryGateRunner(evidence=evidence, adapter=adapter)
    paused = runner.run_r01()
    before_path = next(tmp_path.rglob("before.json"))
    review_path = next(tmp_path.rglob("recovery-review.json"))
    before = json.loads(before_path.read_text())
    review = json.loads(review_path.read_text())
    expected = {name: secret_proof(name) for name in (*REQUIRED, *present)}
    assert before["protected_resources"] == expected
    assert review["before_sha256"] == hashlib.sha256(before_path.read_bytes()).hexdigest()
    assert paused["review_sha256"] == hashlib.sha256(review_path.read_bytes()).hexdigest()
    assert adapter.calls == []
    attest_recovery(evidence, "R01", paused["review_sha256"])
    assert runner.resume_r01()["status"] == "passed"
    assert complete_gate(runner, evidence, "R02")["status"] == "passed"
    for gate in ("R01", "R02"):
        final = evidence.passed_artifact_json(gate, "stateful-recovery.json")["value"]
        assert final["after"]["protected_resources"] == expected


@pytest.mark.parametrize("name", OPTIONAL)
@pytest.mark.parametrize("appears", [True, False])
def test_optional_presence_change_after_attestation_fails_closed(tmp_path, name, appears):
    evidence = recovery_ledger(tmp_path, "R01")
    adapter = OptionalSecretState(() if appears else (name,))
    runner = RecoveryGateRunner(evidence=evidence, adapter=adapter)
    paused = runner.run_r01()
    attest_recovery(evidence, "R01", paused["review_sha256"])
    if appears:
        adapter.secrets[name] = secret_proof(name)
    else:
        del adapter.secrets[name]
    with pytest.raises(GateFailed, match="protected_resources"):
        runner.resume_r01()
    assert evidence.failed_gate == "R01"
    assert adapter.calls == ["delete:gateway"]


@pytest.mark.parametrize("stage", ["during", "after"])
@pytest.mark.parametrize("field,value", [
    ("uid", "replacement-uid"), ("resource_version", "42"),
    ("key_inventory_sha256", "a" * 64), ("value_sha256", "b" * 64),
])
def test_optional_identity_and_digest_drift_rejected_during_and_after(
    tmp_path, stage, field, value,
):
    evidence = recovery_ledger(tmp_path, "R01")
    adapter = OptionalSecretState(OPTIONAL)
    adapter.result_change = (stage, lambda secrets: secrets[OPTIONAL[0]].update({field: value}))
    runner = RecoveryGateRunner(evidence=evidence, adapter=adapter)
    paused = runner.run_r01()
    attest_recovery(evidence, "R01", paused["review_sha256"])
    with pytest.raises(GateFailed, match="protected_resources"):
        runner.resume_r01()
    assert adapter.calls == ["delete:gateway"]


@pytest.mark.parametrize("when", ["between_gates", "after_r02_attestation"])
@pytest.mark.parametrize("appears", [True, False])
def test_optional_presence_cannot_change_at_r02_boundary(tmp_path, when, appears):
    evidence = recovery_ledger(tmp_path, "R01")
    adapter = OptionalSecretState(() if appears else OPTIONAL)
    runner = RecoveryGateRunner(evidence=evidence, adapter=adapter)
    complete_gate(runner, evidence, "R01")
    if when == "after_r02_attestation":
        paused = runner.run_r02()
        attest_recovery(evidence, "R02", paused["review_sha256"])
    if appears:
        adapter.secrets[OPTIONAL[2]] = secret_proof(OPTIONAL[2])
    else:
        del adapter.secrets[OPTIONAL[2]]
    with pytest.raises(GateFailed, match="protected_resources"):
        if when == "between_gates":
            runner.run_r02()
        else:
            runner.resume_r02()
    assert evidence.failed_gate == "R02"


@pytest.mark.parametrize("invalid", ["missing_fixed", "unknown", "bad_proof"])
def test_runner_rejects_invalid_initial_secret_inventory(tmp_path, invalid):
    evidence = recovery_ledger(tmp_path, "R01")
    adapter = OptionalSecretState(OPTIONAL)
    if invalid == "missing_fixed":
        del adapter.secrets[REQUIRED[0]]
    elif invalid == "unknown":
        adapter.secrets["aiops-unapproved-secret"] = secret_proof("unknown")
    else:
        adapter.secrets[OPTIONAL[0]]["value_sha256"] = "invalid"
    with pytest.raises(GateFailed, match="Secret"):
        RecoveryGateRunner(evidence=evidence, adapter=adapter).run_r01()
    assert adapter.calls == []


def test_optional_inventory_still_requires_bound_operator_attestation(tmp_path):
    evidence = recovery_ledger(tmp_path, "R01")
    adapter = OptionalSecretState(OPTIONAL)
    runner = RecoveryGateRunner(evidence=evidence, adapter=adapter)
    runner.run_r01()
    attest_recovery(evidence, "R01", "0" * 64)
    with pytest.raises(GateFailed, match="attestation did not bind"):
        runner.resume_r01()
    assert adapter.calls == []


class NamedSecretCommands(KubeCommands):
    """只允许精确具名GET；不使用真实kubectl/网络/Secret。"""

    def __init__(self, present=()):
        super().__init__()
        self.payload = {"items": [{
            "kind": "Secret",
            "metadata": {"name": name, "uid": f"uid-{name}", "resourceVersion": "41"},
            "data": {"test-key": "b25seS1maXh0dXJl"},
        } for name in (*REQUIRED, *present)]}
        self.exit_code = 0
        self.raw = None
        self.secret_reads = []

    def run(self, command, **kwargs):
        command = tuple(command)
        if command[5:7] != ("get", "secret"):
            return super().run(command, **kwargs)
        self.secret_reads.append(command)
        assert command == (
            "kubectl", "--context", "pilot-context", "-n", "aiops-system",
            "get", "secret", *REQUIRED, *OPTIONAL, "--ignore-not-found=true", "-o", "json",
        )
        return CommandResult(
            command, self.exit_code,
            json.dumps(self.payload) if self.raw is None else self.raw,
            "controlled read failure" if self.exit_code else "", 0.1,
        )


def kubernetes_adapter(tmp_path, commands):
    release = tmp_path / "release"
    release.mkdir()
    return KubernetesRecoveryAdapter(
        commands=commands, public_probe=PublicProbe(), release_root=release,
        candidate_sha256="a" * 64, kube_context="pilot-context",
        cluster_identity_sha256="b" * 64, pod_deleter=PodDeleter(commands),
        sleep=lambda _seconds: None, monotonic=lambda: 0.0,
    )


@pytest.mark.parametrize("present", [(), OPTIONAL[:2], OPTIONAL])
def test_kubernetes_adapter_reads_only_named_optional_secrets(tmp_path, present):
    commands = NamedSecretCommands(present)
    scope = load_recovery_scope(recovery_ledger(tmp_path / "ledger", "R01"))
    snapshot = kubernetes_adapter(tmp_path, commands).snapshot(scope)
    assert snapshot["protected_resources"] == {
        name: secret_proof(name) for name in (*REQUIRED, *present)
    }
    assert len(commands.secret_reads) == 1
    assert "b25seS1maXh0dXJl" not in json.dumps(snapshot)


@pytest.mark.parametrize("error", [
    "forbidden", "not_found_error", "invalid_json", "not_object", "no_items",
    "items_not_list", "non_object_item", "duplicate", "unknown", "wrong_kind",
    "bad_metadata", "bad_data", "bad_data_value", "missing_fixed",
])
def test_kubernetes_adapter_rejects_errors_and_abnormal_secret_responses(tmp_path, error):
    commands = NamedSecretCommands(OPTIONAL)
    if error in {"forbidden", "not_found_error"}:
        commands.exit_code = 1
        commands.raw = "Forbidden" if error == "forbidden" else "NotFound"
    elif error == "invalid_json":
        commands.raw = "{"
    elif error == "not_object":
        commands.payload = []
    elif error == "no_items":
        commands.payload = {}
    elif error == "items_not_list":
        commands.payload = {"items": {}}
    elif error == "non_object_item":
        commands.payload["items"].append(None)
    elif error == "duplicate":
        commands.payload["items"].append(copy.deepcopy(commands.payload["items"][-1]))
    elif error == "missing_fixed":
        commands.payload["items"].pop(0)
    else:
        item = commands.payload["items"][-1]
        if error == "unknown":
            item["metadata"]["name"] = "aiops-unapproved-secret"
        elif error == "wrong_kind":
            item["kind"] = "ConfigMap"
        elif error == "bad_metadata":
            item["metadata"] = []
        elif error == "bad_data":
            item["data"] = []
        elif error == "bad_data_value":
            item["data"] = {"test-key": 42}
    scope = load_recovery_scope(recovery_ledger(tmp_path / "ledger", "R01"))
    with pytest.raises((RuntimeError, ValueError)):
        kubernetes_adapter(tmp_path, commands).snapshot(scope)
    assert len(commands.secret_reads) == 1
