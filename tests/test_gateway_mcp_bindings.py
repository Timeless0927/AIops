"""MCP verification identities and bound invocation via public Module interfaces."""
from __future__ import annotations

import copy
import hashlib
import itertools
import io
import json

import pytest

from apps.aiops_k8s_gateway import incident as _incident  # noqa: F401 - assemble required schema
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry, MCPRegistryError
from apps.aiops_k8s_gateway.resource_types import ResourceTypes
from test_gateway_resource_type_registration import enable

CONTEXT = dict(actor_id="admin", reason="reviewed", request_id="verify")
TARGET = {"resource_type": "synthetic.netdevice@1", "identity": {"device": "router-1", "site": "east"}}
SCOPES = [{"resource_type": TARGET["resource_type"], "match": {"device": None, "site": "east"}}]
POLICY = [{"name": "netdev_interfaces", "version": "1", "read_only": True, "mutation": False}]
HEALTH = {"status": "ok", "capabilities": [{**POLICY[0], "path": "/interfaces"}]}


def registry(tmp_path):
    ids, revisions, verifications = (itertools.count(1) for _ in range(3))
    key = tmp_path / "mcp-key"
    key.write_bytes(b"k" * 32)
    owner = MCPRegistry(tmp_path / "gateway.db", key_path=key, clock=lambda: 1000,
                        id_factory=lambda: f"mcp-{next(ids)}", revision_id=lambda: f"r{next(revisions)}",
                        verification_id=lambda: f"v{next(verifications)}", nonce_source=lambda n: b"n" * n)
    enable(ResourceTypes(owner.database))
    return owner


def create(owner, *, policy=POLICY, scopes=SCOPES):
    return owner.create(name="synthetic", endpoint="https://fixture.invalid", credential="private-key",
                        capabilities=policy, scopes=scopes, enabled=True, **CONTEXT)


def verify(owner, health=HEALTH, integration_id="mcp-1"):
    return owner.verify(integration_id, probe=lambda *_: copy.deepcopy(health), **CONTEXT)


def bindings(owner, target=TARGET):
    with owner.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return owner.provider_bindings_in(conn, target=target)


def denial(owner, binding, target=TARGET):
    with owner.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return owner.binding_denial_in(conn, binding, target=target)


def invoke(owner, binding, **kwargs):
    return owner.invoke_bound(binding, {"query": "up"}, target=TARGET, actor_id="sre", request_id="call", **kwargs)


def test_verification_same_content_preserves_identity_and_bound_call(tmp_path):
    owner = registry(tmp_path)
    create(owner)
    assert verify(owner)["verification"]["state"] == "verified"
    first = bindings(owner)["netdev_interfaces"]
    verify(owner)
    assert bindings(owner)["netdev_interfaces"] == first
    assert denial(owner, first) is None
    with owner.database.connect() as conn:
        rows = conn.execute("SELECT * FROM mcp_verifications").fetchall()
        assert len(rows) == 1 and rows[0]["id"] == "v1"
        canonical = json.dumps(HEALTH["capabilities"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        assert rows[0]["observed_json"] == canonical
        assert rows[0]["digest"] == hashlib.sha256(canonical.encode()).hexdigest()
        assert rows[0]["verified_by"] == "admin" and rows[0]["verified_at"] == 1000
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE action='mcp_integration_verify'").fetchone()[0] == 2
    assert invoke(owner, first, send=lambda *a, **k: {"data": {}})["source"]["verification_id"] == "v1"
    # This typed target selects the grant snapshot, including generic providers.
    snapshot = owner.authorized_snapshot(TARGET, actor_id="sre", request_id="grant")
    assert set(snapshot)=={'netdev_interfaces'} and snapshot['netdev_interfaces']['verification_id']=='v1'


def test_verification_id_reuse_old_grant_never_revives_after_path_restore(tmp_path):
    owner = registry(tmp_path)
    create(owner)
    verify(owner)
    old = bindings(owner)["netdev_interfaces"]
    changed = copy.deepcopy(HEALTH)
    changed["capabilities"][0]["path"] = "/interfaces-v2"
    verify(owner, changed)
    middle = bindings(owner)["netdev_interfaces"]
    assert middle["verification_id"] == "v2"
    assert denial(owner, old) == "verification_changed"
    verify(owner)
    restored = bindings(owner)["netdev_interfaces"]
    assert restored["verification_id"] == "v3"
    assert restored["verification_digest"] == old["verification_digest"] != middle["verification_digest"]
    assert denial(owner, old) == denial(owner, middle) == "verification_changed"
    sent = []
    with pytest.raises(MCPRegistryError) as exc:
        invoke(owner, old, send=lambda *a, **k: sent.append(a))
    assert exc.value.code == "verification_changed" and not sent
    assert invoke(owner, restored, send=lambda *a, **k: {"ok": True})["source"]["verification_id"] == "v3"


@pytest.mark.parametrize("field,value", [("name", "other"), ("version", "2"),
    ("read_only", False), ("read_only", 1), ("mutation", True), ("mutation", 0), ("mutation", None)])
def test_verification_requires_exact_declaration_and_strict_booleans(tmp_path, field, value):
    owner = registry(tmp_path)
    create(owner)
    observed = copy.deepcopy(HEALTH)
    observed["capabilities"][0][field] = value
    assert verify(owner, observed)["verification"]["reason_code"] == "capability_snapshot_changed"
    assert not bindings(owner)
    with owner.database.connect() as conn:
        assert not conn.execute("SELECT * FROM mcp_verifications").fetchall()


@pytest.mark.parametrize("policy", [[{**POLICY[0], "read_only": False}], [{**POLICY[0], "mutation": True}]])
def test_verification_declared_mutation_is_never_authorized(tmp_path, policy):
    owner = registry(tmp_path)
    create(owner, policy=policy)
    health = {"status": "ok", "capabilities": [{**policy[0], "path": "/interfaces"}]}
    assert verify(owner, health)["verification"]["state"] == "failed"
    assert not bindings(owner)


def test_bound_compares_every_frozen_identity_and_rejects_ambiguous_owner(tmp_path):
    owner = registry(tmp_path)
    create(owner)
    verify(owner)
    bound = bindings(owner)["netdev_interfaces"]
    for key, code in (("integration_id", "integration_changed"), ("integration_revision", "integration_changed"),
                      ("verification_id", "verification_changed"), ("verification_digest", "verification_changed")):
        assert denial(owner, {**bound, key: "different"}) == code
    assert denial(owner, {**bound, "capability_version": "2"}) == "integration_unavailable"
    create(owner)
    verify(owner, integration_id="mcp-2")
    assert not bindings(owner)
    assert denial(owner, bound) == "integration_unavailable"
    with pytest.raises(MCPRegistryError) as exc:
        invoke(owner, bound, send=lambda *a, **k: pytest.fail("ambiguous call sent"))
    assert exc.value.code == "integration_unavailable"


def test_bound_generic_scope_requires_exact_type_and_complete_identity(tmp_path):
    owner = registry(tmp_path)
    create(owner)
    verify(owner)
    bound = bindings(owner)["netdev_interfaces"]
    for target in ({**TARGET, "resource_type": "synthetic.netdevice@2"},
                   {**TARGET, "identity": {"device": "router-1", "site": "west"}},
                   {**TARGET, "identity": {"device": "router-1"}},
                   {**TARGET, "identity": {**TARGET["identity"], "extra": "east"}},
                   {"resources": [{"cluster_id": "cluster-a", "namespace": "east"}]}):
        assert not bindings(owner, target)
        assert denial(owner, bound, target) == "integration_unavailable"


def test_bound_disjoint_scope_rejects_and_audits_without_sending(tmp_path):
    owner = registry(tmp_path)
    create(owner)
    verify(owner)
    bound = bindings(owner)["netdev_interfaces"]
    disjoint = {**TARGET, "identity": {**TARGET["identity"], "site": "west"}}
    assert owner.authorized_snapshot(disjoint, actor_id="sre", request_id="scope-grant") == {}
    sent = []
    with pytest.raises(MCPRegistryError) as exc:
        owner.invoke_bound(
            bound, {}, target=disjoint, actor_id="sre", request_id="scope-call",
            send=lambda *args, **kwargs: sent.append(args),
        )
    assert exc.value.code == "integration_unavailable" and sent == []
    with owner.database.connect() as conn:
        [audit] = conn.execute("SELECT * FROM admin_audit WHERE request_id='scope-call'").fetchall()
    assert (audit["actor_id"], audit["target_id"], audit["action"], audit["reason"], audit["result"]) == (
        "sre", "mcp-1", "mcp_integration_invoke_denied", "integration_unavailable", "rejected",
    )
    assert json.loads(audit["after_json"]) == bound


@pytest.mark.parametrize("changes", ["enabled=0", "health_status='unavailable'", "verification_state='failed'"])
def test_bound_rechecks_availability_even_when_frozen_ids_still_match(tmp_path, changes):
    owner = registry(tmp_path)
    create(owner)
    verify(owner)
    bound = bindings(owner)["netdev_interfaces"]
    with owner.database.connect() as conn:
        conn.execute(f"UPDATE mcp_integrations SET {changes}")
    assert not bindings(owner)
    assert denial(owner, bound) == "integration_unavailable"
    with pytest.raises(MCPRegistryError) as exc:
        invoke(owner, bound, send=lambda *a, **k: pytest.fail("unavailable provider called"))
    assert exc.value.code == "integration_unavailable"


def test_bound_invocation_uses_frozen_path_outside_transaction_and_traces_source(tmp_path):
    owner = registry(tmp_path)
    create(owner)
    verify(owner)
    bound = bindings(owner)["netdev_interfaces"]
    with owner.database.connect() as conn:
        snapshot = copy.deepcopy(HEALTH["capabilities"])
        snapshot[0]["path"] = "/mutable-poison"
        conn.execute("UPDATE mcp_integrations SET capability_snapshot_json=?", (json.dumps(snapshot),))
    calls = []
    def send(*args, **kwargs):
        with owner.database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")  # A held I/O transaction would lock this second writer.
            assert conn.execute("SELECT 1 FROM admin_audit WHERE action='mcp_integration_invoke_authorized'").fetchone()
        calls.append((args, kwargs))
        return {"data": {"interfaces": []}, "source": "untrusted"}
    result = invoke(owner, bound, send=send)
    assert calls == [(("https://fixture.invalid", "/interfaces", "private-key", {"query": "up"}, "call"), {"timeout": 5})]
    assert result["result"]["source"] == "untrusted"
    assert result["source"] == {"provider_kind": "mcp", "ref": "mcp-1",
                                **{k: bound[k] for k in ("integration_revision", "verification_id", "verification_digest")}}
    with owner.database.connect() as conn:
        audits = conn.execute("SELECT * FROM admin_audit WHERE request_id='call' ORDER BY id").fetchall()
    assert [row["action"] for row in audits] == ["mcp_integration_invoke_authorized", "mcp_integration_invoke"]
    for audit in audits:
        assert audit["result"] == "success"
        assert json.loads(audit["after_json"]) == bound
        assert "private-key" not in audit["after_json"]


def test_bound_send_failure_and_disable_are_audited_without_retry(tmp_path):
    owner = registry(tmp_path)
    created = create(owner)
    verify(owner)
    bound = bindings(owner)["netdev_interfaces"]
    calls = []
    def fail(*args, **kwargs):
        calls.append(kwargs)
        raise TimeoutError("provider secret")
    with pytest.raises(MCPRegistryError) as exc:
        invoke(owner, bound, timeout=2, send=fail)
    assert exc.value.code == "integration_unavailable" and calls == [{"timeout": 2}]
    owner.update(created["id"], name="disabled", endpoint=created["endpoint"], credential=None, capabilities=POLICY,
                 scopes=SCOPES, enabled=False, expected_revision=created["revision"], **CONTEXT)
    assert denial(owner, bound) == "integration_changed"
    assert not bindings(owner)
    with owner.database.connect() as conn:
        failure = conn.execute("SELECT * FROM admin_audit WHERE action='mcp_integration_invoke'").fetchone()
        assert failure["result"] == "failed" and json.loads(failure["after_json"])["verification_id"] == "v1"
        assert "provider secret" not in str(dict(failure))


def test_verification_failure_recovery_and_new_revision_never_reuse_prior_identity(tmp_path):
    owner = registry(tmp_path)
    created = create(owner)
    verify(owner)
    old = bindings(owner)["netdev_interfaces"]
    verify(owner, {"status": "unavailable"})
    assert not bindings(owner) and denial(owner, old) == "verification_changed"
    verify(owner)
    recovered = bindings(owner)["netdev_interfaces"]
    assert recovered["verification_id"] != old["verification_id"]
    updated = owner.update(created["id"], name="new revision", endpoint=created["endpoint"], credential=None,
                           capabilities=POLICY, scopes=SCOPES, enabled=True,
                           expected_revision=created["revision"], **CONTEXT)
    assert not bindings(owner)
    verify(owner)
    current = bindings(owner)["netdev_interfaces"]
    assert current["integration_revision"] == updated["revision"] != old["integration_revision"]
    assert current["verification_digest"] == recovered["verification_digest"] == old["verification_digest"]
    assert len({current["verification_id"], recovered["verification_id"], old["verification_id"]}) == 3
    assert denial(owner, old) == denial(owner, recovered) == "integration_changed"


def test_verification_order_is_canonical_and_inflight_configuration_change_is_rejected(tmp_path):
    owner = registry(tmp_path)
    policy = [*POLICY, {**POLICY[0], "name": "netdev_status"}]
    created = create(owner, policy=policy)
    health = {"status": "ok", "capabilities": [{**item, "path": "/" + item["name"]} for item in policy]}
    verify(owner, health)
    old = bindings(owner)
    verify(owner, {**health, "capabilities": list(reversed(health["capabilities"]))})
    assert bindings(owner) == old
    def probe(*args):
        owner.update(created["id"], name="raced", endpoint=created["endpoint"], credential=None,
                     capabilities=policy, scopes=SCOPES, enabled=True, expected_revision=created["revision"], **CONTEXT)
        return health
    with pytest.raises(MCPRegistryError) as exc:
        owner.verify(created["id"], probe=probe, **CONTEXT)
    assert exc.value.code == "revision_conflict" and not bindings(owner)
    with owner.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM mcp_verifications").fetchone()[0] == 1


def test_bound_real_http_adapter_serializes_credential_request_and_timeout_without_network(tmp_path, monkeypatch):
    from urllib import request
    owner = registry(tmp_path)
    create(owner)
    calls = []
    def urlopen(outbound, *, timeout):
        calls.append((outbound, timeout))
        payload = HEALTH if outbound.method == "GET" else {"data": {"ok": True}}
        return io.BytesIO(json.dumps(payload).encode())
    monkeypatch.setattr(request, "urlopen", urlopen)
    assert owner.verify("mcp-1", **CONTEXT)["verification"]["state"] == "verified"
    bound = bindings(owner)["netdev_interfaces"]
    assert invoke(owner, bound, timeout=2)["result"] == {"data": {"ok": True}}
    invoke(owner, bound)
    assert [timeout for _, timeout in calls] == [3, 2, 5]
    outbound = calls[1][0]
    assert outbound.full_url == "https://fixture.invalid/interfaces"
    assert outbound.get_header("Authorization") == "Bearer private-key"
    assert outbound.get_header("X-request-id") == outbound.get_header("X-correlation-id") == "call"
    assert json.loads(outbound.data) == {"query": "up"}


def test_s3_cannot_open_with_ordinary_sender(tmp_path):
    from observability_read_fixtures import signed_source,READ_SCOPE
    f=signed_source(tmp_path);target=dict(resource_type=READ_SCOPE.resource_type_revision,identity=READ_SCOPE.identity)
    value=f.registry.authorized_snapshot(target,actor_id='fixture',request_id='grant',context_digest='a'*64,deadline=12)
    sent=[]
    for capability in ('query_metrics','query_logs'):
        binding={k:v for k,v in value[capability].items() if k not in ('name','version','enabled','read_only','mutation')}
        with pytest.raises(MCPRegistryError):f.registry.invoke_bound(binding,{},target=target,actor_id='fixture',request_id='call',send=lambda *a,**kw:sent.append(a))
    assert sent==[]


def test_default_attested_route_and_ordinary_send_remain_closed(tmp_path):
    from tests.observability_read_fixtures import signed_source,READ_SCOPE,ANCHOR,END
    from apps.aiops_k8s_gateway.observability_reads import ObservabilityReads
    from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
    f=signed_source(tmp_path)
    target=dict(resource_type=READ_SCOPE.resource_type_revision,identity=READ_SCOPE.identity)
    snap=f.registry.authorized_snapshot(target,actor_id='fixture',request_id='grant',context_digest='a'*64,deadline=12)
    frozen={k+'@1':{n:v for n,v in b.items() if n not in ('name','version','enabled','mutation','read_only','source_check')}
            for k,b in snap.items() if k.startswith('query_')}
    reader=ObservabilityReads(f.registry,audit=GatewayAudit(f.db),clock=lambda:f.now[0],monotonic=lambda:0,fact_id=lambda:'unused')
    plan=reader.prepare(READ_SCOPE,'query_metrics',{'metric':'pod_ready','window':'1h','end':END},frozen,ANCHOR,'route',
        anchor=f.anchor,tool_revision='query_metrics@1',context_digest='a'*64,deadline=12)
    binding=json.loads(plan.configuration)['bindings']['query_metrics']
    closed=MCPRegistry(f.db,clock=lambda:f.now[0],monotonic=lambda:0,read_authority=f.source)
    options=dict(target=target,actor_id='fixture',request_id='route',source_check=plan.material,context_digest='a'*64)
    with pytest.raises(MCPRegistryError):closed.invoke_read_phase(binding,json.loads(plan.ownership_request),deadline=12,
        call_id='read-id',read_scope={k:json.loads(plan.configuration)[k] for k in ('arguments','anchor','spec','target')},
        prepare_send=lambda:None,authorize_send_in=lambda conn,**kw:None,**options)
    def never(*a,**kw):pytest.fail('ordinary synthetic send opened S3')
    with pytest.raises(MCPRegistryError):f.registry.invoke_bound(binding,{},send=never,**options)
    assert not f.sent


def test_read_auth_preparation_is_outside_transaction_and_rechecked(tmp_path, monkeypatch):
    from test_observability_source_reader_contract import wire_state
    from apps.aiops_k8s_gateway.tool_access import ToolAccessError
    from test_gateway_registry_source import instant
    f = wire_state(tmp_path, monkeypatch)
    def revoke():
        current=f.mcp.get('prom-test')
        f.mcp.update('prom-test',name='changed',endpoint=current['endpoint'],credential=None,
            capabilities=current['capabilities'],scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in [{'cluster_id':'cluster-test','namespace':'shop'}]],
            enabled=True,expected_revision=current['revision'],actor_id='operator',reason='revoke',request_id='revoke')
    f.auth_hook = revoke
    with pytest.raises(ToolAccessError):
        f.wire_invoke()
    assert f.auth_calls == [12] and not f.mcp_calls
