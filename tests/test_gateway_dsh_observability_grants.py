"""S3 issuance through real Chat/client/SQLite, with isolated synthetic sources.

WiringRegistry's fixture_owner alias is NOT a production metrics scope proof.
Only transport is replaced; authorization, Registry checks and transactions run.
"""
import copy
import itertools
import json
import sqlite3
from functools import partial

import pytest

from aiops.contracts.dsh import validate
from apps.aiops_k8s_gateway.dsh_chat import DshChat
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.skill_registry import SkillRegistry
from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolLimits
from dsh_resource_target_fixtures import runtime_client
from test_gateway_dsh_chat import Runtime, start
from test_gateway_tool_access_observability import observation_state
from test_gateway_tool_registry import approve, context
from tool_access_fixtures import rows, change


def chat_scene(tmp_path):
    f = observation_state(tmp_path, anchored=False, tools=("k8s_deployment_status@1",))
    ids = itertools.count(10000)
    class Native(Runtime):
        def submit(self, native_id, payload):
            payload = copy.deepcopy(payload)
            grant = payload.pop("tool_grant", None)
            if grant:
                validate("DshToolGrant", grant)
            self.grants.append(grant)
            return super().submit(native_id, payload)
    native = Native()
    native.grants, native.epoch = [], f.health["runtime_epoch"]
    native.health = lambda **_: copy.deepcopy(f.health)
    client, f.opener = runtime_client(native)
    f.native = native
    f.chat = f.chats.create(f.session.actor.actor_id, engine="dsh", idempotency_key="s3-chat")["id"]
    f.skills = SkillRegistry(f.state.database, clock=lambda: f.state.now[0],
        id_factory=lambda: f"s3-skill-{next(ids)}")
    mcp = MCPRegistry(f.state.database, clock=lambda: f.state.now[0])
    snapshot = mcp.authorized_snapshot
    f.after_snapshot, f.snapshot_checks, f.binding_checks, f.context_checks = None, 0, [], 0
    def external_snapshot(*args, **kwargs):
        value = snapshot(*args, **kwargs)
        with f.state.database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")  # no snapshot lock or Chat reservation
            assert not conn.execute("SELECT 1 FROM dsh_chat_inputs WHERE chat_id=?", (f.chat,)).fetchone()
        f.snapshot_checks += 1
        f.snapshot = copy.deepcopy(value)
        if f.after_snapshot:
            f.after_snapshot(value)
        return value
    mcp.authorized_snapshot = external_snapshot
    binding_denial = mcp.binding_denial_in
    def revalidate(conn, binding, **kwargs):
        assert conn.in_transaction
        if f.snapshot_checks:
            assert conn.execute("SELECT 1 FROM dsh_chat_inputs WHERE chat_id=? AND admission='reserved'", (f.chat,)).fetchone()
        if f.snapshot_checks:f.binding_checks.append(copy.deepcopy(binding))
        return binding_denial(conn, binding, **kwargs)
    mcp.binding_denial_in = revalidate
    real_context = partial(DshChat.check_tool_context_in, chats=f.chats)
    def current_context(conn, ctx):
        assert conn.in_transaction
        f.context_checks += 1
        real_context(conn, ctx)
    f.access = ToolAccess(f.state.database, f.state.reads, f.registry, lambda **_: f.read_manifest(), client.health,
        {"chat": current_context}, authorization=f.state.authorization, chats=f.chats,
        mcp=mcp, skills=f.skills, clock=lambda: f.state.now[0], limits=ToolLimits(),
        id_factory=lambda: f"chat-tool-{next(ids)}", handle_factory=lambda: f"chat-cap-{next(ids):034d}")
    f.chat_core = DshChat(f.state.database, f.chats, f.state.reads, client, lambda: native.digest,
        authorization=f.state.authorization, process_epoch="s3-fixture", clock=lambda: f.state.now[0],
        tool_access=f.access, model_status=lambda _: {"readiness": "ready", "context_window_tokens": 65536,
            "configuration_revision": native.model_revision, "runtime": {"state": "ready",
                "active_model_revision": native.model_revision, "runtime_epoch": native.epoch}})
    payload = start(f.scope.deployment_target_id)
    payload.pop("query_type")
    f.submit = lambda: f.chat_core.submit_input(f.session, f.chat, payload, request_id="s3-chat-input")
    return f


def grants(f):
    sessions = {r["id"] for r in rows(f, "tool_sessions") if r["context_id"] == f.chat}
    return [r for r in rows(f, "tool_grants") if r["tool_session_id"] in sessions]


def skill(f, capability=None):
    kwargs = dict(actor_id="fixture-admin", reason="isolated synthetic fixture", request_id="s3-skill")
    requirements = [{"integration_id": f.integration["id"], "integration_revision": f.integration["revision"],
        "name": capability, "version": next(c["version"] for c in f.capabilities if c["name"]==capability)}] if capability else []
    item = f.skills.create(name=capability or "healthy", instruction="Explain observations", workflow=["Read"],
        scopes=[{"resource_type":f.scope.resource_type_revision,"match":dict(f.scope.identity)}], required_mcp=requirements, **kwargs)
    f.skills.set_enabled(item["id"], version=1, expected_active_version=None,
        mcp_integrations=f.mcp.list(), **kwargs)
    return item


def disable_metrics(f):
    f.tools.transition("query_metrics@1", state="disabled", expected_seq=3, **context(f.tools, "disable"))


def replace_capabilities(f, item, caps, *, enabled=True):
    current = f.mcp.update(item["id"], expected_revision=item["revision"], name="Synthetic changed",
        endpoint=item["endpoint"], credential=None, capabilities=caps, scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in f.scopes],
        enabled=enabled, actor_id="fixture-admin", reason="isolated fixture", request_id="change")
    if enabled:
        f.mcp.verify(current["id"], actor_id="fixture-admin", reason="fixture", request_id="verify-changed",
            probe=lambda *_: {"status": "ok", "capabilities": [{**cap, "path": "/" + cap["name"]} for cap in caps]})
    return current


def split_sources(f):
    """Independent synthetic logs owner allows changing metrics A without logs drift."""
    caps = f.capabilities
    f.integration = replace_capabilities(f, f.integration, [c for c in caps if c["name"] != "query_logs"])
    f.capabilities = [c for c in caps if c["name"] == "query_logs"]
    f.logs_integration = f.add_integration()
    f.capabilities = caps


def assert_healthy_only(f):
    receipt, created = f.submit()
    assert created and receipt["admission"] == "submitted"
    grant = f.native.grants[-1]
    assert grant, [(r["result"], r["after_json"]) for r in rows(f, "admin_audit") if r["action"] == "tool_grant_denied"]
    assert grant and "k8s_deployment_status" in {t["name"] for t in grant["tools"]}
    assert not {"query_metrics", "query_logs"} & {t["name"] for t in grant["tools"]}
    assert grant["max_result_bytes"] == 96 * 1024
    row = grants(f)[0]
    assert json.loads(row["provider_bindings_json"]) == {}
    assert json.loads(row["tool_revisions_json"]) == [t["name"] + "@" + str(t["version"]) for t in grant["tools"]]
    assert f.snapshot_checks == f.context_checks == 1 and not f.sent
    return grant


def test_ordinary_source_grant_needs_no_enterprise_proof_or_read_assembly(tmp_path):
    f=chat_scene(tmp_path)
    skill(f);skill(f,'query_logs');skill(f,'query_metrics')
    receipt,created=f.submit()
    assert created and receipt['admission']=='submitted'
    g=f.native.grants[-1]
    assert {'query_metrics','query_logs','k8s_deployment_status'} <= {t['name'] for t in g['tools']}
    assert g['max_result_bytes']==160*1024 and len(g['skills'])==3
    bindings=json.loads(grants(f)[0]['provider_bindings_json'])
    assert bindings['query_logs@1']['ownership_source']==bindings['query_metrics@1']
    assert f.snapshot_checks==f.context_checks==1 and not f.sent
    assert f.submit()[1] is False and f.snapshot_checks==len(f.native.calls)==1


def test_logs_hidden_dependency_does_not_authorize_a_disabled_metrics_tool(tmp_path):
    f=chat_scene(tmp_path);disable_metrics(f)
    f.submit();g=f.native.grants[-1]
    assert 'query_logs' in {t['name'] for t in g['tools']}
    assert 'query_metrics' not in {t['name'] for t in g['tools']}
    bindings=json.loads(grants(f)[0]['provider_bindings_json'])
    assert 'query_metrics@1' not in bindings and bindings['query_logs@1']['ownership_source']
    assert f.context_checks==f.snapshot_checks==1 and not f.sent


@pytest.mark.parametrize("failure", ["missing", "revision", "ambiguous", "owner_switch"])
def test_synthetic_logs_dependency_never_resolved_again_and_failure_is_local(tmp_path, failure):
    f = chat_scene(tmp_path)
    disable_metrics(f)
    split_sources(f)
    def drift(snapshot):
        if failure == "missing":
            snapshot["query_logs"].pop("ownership_source", None)
        elif failure == "revision":
            replace_capabilities(f, f.integration, [c for c in f.capabilities if c["name"] != "query_logs"])
        else:
            if failure == "owner_switch":
                replace_capabilities(f, f.integration, [c for c in f.capabilities if c["name"] != "query_logs"], enabled=False)
            f.capabilities = [c for c in f.capabilities if c["name"] != "query_logs"]
            f.replacement = f.add_integration()
    f.after_snapshot = drift
    assert_healthy_only(f)
    checked_metrics = [b for b in f.binding_checks if b["capability"] == "query_metrics"]
    assert all(b['integration_id']==f.integration['id'] for b in checked_metrics)


def test_current_logs_revocation_prunes_only_logs_and_dependent_skill(tmp_path):
    f = chat_scene(tmp_path)
    split_sources(f)
    # Requirements reference the independent logs integration, never the metrics owner.
    metrics_owner = f.integration
    f.integration = f.logs_integration
    skill(f, "query_logs")
    f.integration = metrics_owner
    f.after_snapshot = lambda _: replace_capabilities(f, f.logs_integration,
        [c for c in f.capabilities if c["name"] == "query_logs"], enabled=False)
    f.submit();grant=f.native.grants[-1]
    assert 'query_logs' not in {t['name'] for t in grant['tools']} and 'query_metrics' in {t['name'] for t in grant['tools']}
    assert set(json.loads(grants(f)[0]['provider_bindings_json']))=={'query_metrics@1'}
    assert grant['skills']==[] and grant['max_result_bytes']==160*1024


def test_topology_gate_rejects_whole_manifest_before_local_omission(tmp_path):
    f = chat_scene(tmp_path)
    with f.state.database.connect() as conn:
        from apps.aiops_k8s_gateway.tool_registry import ToolRegistry
        spec = ToolRegistry.get_in(conn, "query_logs@1")
    spec = {key: spec[key] for key in ("version", "provider_kind", "provider_ref", "input_schema", "output_schema",
        "risk", "resource_types", "max_result_bytes", "timeout_seconds", "description", "display")}
    item = approve(f.tools, {**spec, "tool_id": "get_service_topology"})
    f.tools.transition(item["tool_revision"], state="enabled", expected_seq=2, **context(f.tools))
    f.submit()
    assert f.native.grants == [None] and not grants(f) and not f.binding_checks and not f.sent
    audit = [r for r in rows(f, "admin_audit") if r["action"] == "tool_grant_denied"][-1]
    assert audit["result"] == "tool_not_allowed" and json.loads(audit["after_json"])["reason"] == "writer_not_ready"


def test_chat_revalidates_current_scope_after_external_snapshot_before_reservation(tmp_path):
    f = chat_scene(tmp_path)
    f.after_snapshot = lambda _: change(f, "UPDATE role_bindings SET active=0")
    with pytest.raises(ResourceReadError):
        f.submit()
    assert f.snapshot_checks == 1 and not f.context_checks and not f.native.calls and not grants(f)
    assert not [r for r in rows(f, "dsh_chat_inputs") if r["chat_id"] == f.chat]


@pytest.mark.parametrize("action", ["mcp_integration_use", "tool_grant_issue"])
def test_grant_audit_failure_rolls_back_chat_reservation_link_session_and_grant(tmp_path, action):
    f = chat_scene(tmp_path)
    with f.state.database.connect() as conn:
        conn.execute(f"""CREATE TRIGGER fail_grant_audit BEFORE INSERT ON admin_audit
            WHEN NEW.action='{action}' BEGIN SELECT RAISE(ABORT,'controlled audit failure'); END""")
    before = {name: rows(f, name) for name in ("tool_sessions", "tool_grants", "dsh_chat_inputs", "dsh_chat_links")}
    with pytest.raises(sqlite3.IntegrityError, match="controlled audit failure"):
        f.submit()
    assert {name: rows(f, name) for name in before} == before
    assert not f.native.calls and not f.sent
