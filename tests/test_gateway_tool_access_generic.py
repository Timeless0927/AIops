"""Generic dispatch through public owners and real isolated SQLite state."""
from tool_access_fixtures import issuing_input
import copy
from dataclasses import replace
import itertools
import json

import pytest

from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.gateway_db import token_hash
from apps.aiops_k8s_gateway.resource_targets import ResourceTargets
from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolAccessError, ToolContext, ToolLimits, ToolPrincipal
from apps.aiops_k8s_gateway.tool_builtin_adapters import builtin_adapters
from test_gateway_tool_registry import setup_registry, specification, approve, context, governed_registry
from tool_access_fixtures import tool_state, rows, change


def generic_state(tmp_path, *, kind="mcp", spec_changes=None):
    state, registry, mcp, integration = setup_registry(tmp_path)
    target = ResourceTargets(state.database, state.catalog, clock=lambda: state.now[0]).register(
        resource_type="synthetic.netdevice@1", identity={"device": "switch-a", "site": "east"},
        environment="test", service_id=state.service_id, actor_id="admin", fresh_auth_ref="fresh:target",
        reason="fixture target", request_id="target")
    fixture = tool_state(tmp_path, state=state)
    fixture.mcp, fixture.tools, fixture.integration = mcp, registry, integration
    fixture.chats = ChatSessions(state.database, clock=lambda: state.now[0])
    chat_id = fixture.chats.create(state.users["alice"], idempotency_key="generic", engine="dsh")["id"]
    fixture.contexts[chat_id] = "native-generic"
    scope = state.authorization.authorize_resource_read(fixture.session, target["target_id"], request_id="generic-auth")
    fixture.scope, fixture.chat_id = scope, chat_id
    fixture.context = ToolContext("chat", chat_id, "native-generic", scope.actor_id,
                                  scope.deployment_target_id, scope.binding_fingerprint)
    fixture.sent, fixture.after_send = [], None
    fixture.raw = {"target_id": target["target_id"], "anchor": {"metadata": {"serial": "serial-a"}},
        "observed_at": "2026-10-31T00:00:00Z", "data": {"status": "down", "items": [{"phase": "down", "value": 10, "time": "now"}]}, "gaps": []}
    def send(*args, **kwargs):
        fixture.sent.append((args, kwargs))
        if fixture.after_send:
            fixture.after_send()
        return copy.deepcopy(fixture.raw)
    # Replace only the actual network boundary, retaining MCP binding/audit logic.
    original_invoke = mcp.invoke_bound
    mcp.invoke_bound = lambda *args, **kwargs: original_invoke(*args, send=send, **kwargs)
    class SyntheticAdapter:
        risk, provider_package = "read", "platform"
        def dispatch(self, target, arguments, *, request_id, pre_dispatch_in, record_in):
            with state.database.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                denial = pre_dispatch_in(conn)
            if denial:
                from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
                raise ResourceReadError(denial, "Dispatch denied")
            fixture.sent.append(target)
            if fixture.after_send:
                fixture.after_send()
            return copy.deepcopy(fixture.raw)
    adapters = {**builtin_adapters(state.reads), ("synthetic.interfaces", 1): SyntheticAdapter()}
    from apps.aiops_k8s_gateway.tool_registry import ToolRegistry
    registry = ToolRegistry(state.database, adapters=adapters, mcp=mcp, clock=lambda: state.now[0])
    registry.test_state = state
    fixture.tools = registry
    spec = specification()
    if kind == "builtin":
        spec.update(provider_kind=kind, provider_ref={"adapter": "synthetic.interfaces", "adapter_version": 1})
    spec.update(spec_changes or {})
    approved = approve(registry, spec)
    registry.transition(approved["tool_revision"], state="enabled", expected_seq=2, **context(registry))
    ids = itertools.count(1000)
    fixture.core = ToolAccess(state.database, state.reads, fixture.registry,
        fixture.read_manifest, lambda **_: fixture.health, {"chat": lambda *_: None},
        authorization=state.authorization, chats=fixture.chats, mcp=mcp, adapters=adapters,
        clock=lambda: state.now[0], handle_factory=lambda: f"cap-{next(ids):039d}",
        id_factory=lambda: f"generic-{next(ids)}", limits=ToolLimits())
    def issue(tools=("netdev_interfaces@1",)):
        stage = fixture.core.prepare_phase('grant_issue', None, __import__("time").monotonic() + 12)
        with state.database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return fixture.core.issue_grant_in(conn, stage, principal=fixture.principal,
                scope=scope, context_kind="chat", context_id=chat_id, native_id="native-generic",
                issuing_input_id=f"input-{next(ids)}", tools=tools)
    fixture.issue = issue
    fixture.grant = issue()
    assert fixture.grant
    fixture.stage_number = 0
    original_call = fixture.call
    fixture.call = lambda **kwargs: original_call(tool="netdev_interfaces", native_id="native-generic", **kwargs)
    fixture.facts = lambda fact_ids, principal=None, context_value=None: read_facts(fixture, fact_ids, principal, context_value)
    return fixture


def read_facts(fixture, ids, principal=None, context_value=None):
    with fixture.state.database.connect() as conn:
        return fixture.core.accepted_facts_in(conn, context=context_value or fixture.context, fact_ids=ids, principal=principal or fixture.principal, input_operation_id=issuing_input(fixture, fixture.grant))


def disable(fixture):
    current = fixture.tools.get("netdev_interfaces@1")
    fixture.tools.transition("netdev_interfaces@1", state="disabled", expected_seq=current["seq"], **context(fixture.tools))


@pytest.mark.parametrize("kind", ["builtin", "mcp"])
def test_generic_dispatch_persists_and_reads_original_display(tmp_path, kind):
    f = generic_state(tmp_path, kind=kind)
    result = f.invoke(f.call(arguments={"counts": [1.0, 2], "interface": "eth"}))
    fact = result["fact"]
    assert result["status"] == "fetched" and fact["data"] == f.raw["data"]
    assert fact["source"]["provider_kind"] == kind
    assert f.facts([fact["fact_id"], "unknown"]) == [{"tool_revision": fact["tool_revision"], "fact": fact, "display": specification()["display"]}]
    assert rows(f, "tool_fact_payloads")[-1]["chat_expires_at"] > f.state.now[0]
    assert json.loads(rows(f, "tool_session_anchors")[-1]["anchor_json"]) == f.raw["anchor"]
    if kind == "mcp":
        request = f.sent[0][0][3]
        assert request["target"] == {"target_id": f.scope.deployment_target_id,
            "resource_type": f.scope.resource_type_revision, "identity": f.scope.identity}
        assert f.sent[0][1]["timeout"] == 12
        assert request["limits"]["max_result_bytes"] == 65536
        assert fact["source"]["verification_id"]
    disable(f)
    f.state.now[0] += 901  # Historical reads do not require a still-live grant.
    assert f.facts([fact["fact_id"]])[0]["display"] == specification()["display"]


@pytest.mark.parametrize("arguments", [{"target_id": "forged"}, {"identity": {}}, {"device": "other"},
    {"counts": [True]}, {"counts": [1, 2, 3]}, {"counts": [-1]}, {"interface": "eth0"}])
def test_input_schema_and_limits_reject_without_dispatch(tmp_path, arguments):
    f = generic_state(tmp_path)
    with pytest.raises(ToolAccessError) as exc:
        f.invoke(f.call(arguments=arguments))
    assert exc.value.code == "invalid_request" and f.sent == []
    assert rows(f, "tool_fact_payloads") == []


@pytest.mark.parametrize("mutation,code", [
    (lambda r: r.update(target_id="forged"), "scope_unverifiable"),
    (lambda r: r["data"].update(items=[{"phase": "down", "value": True, "time": "now"}]), "scope_unverifiable"),
    (lambda r: r["data"].update(status="x" * 66000), "budget_exhausted"),
    (lambda r: r.update(gaps=["bad-gap"]), "scope_unverifiable"),
    (lambda r: r.update(observed_at="yesterday"), "scope_unverifiable"),
    (lambda r: r.pop("anchor"), "anchor_invalid"),
    (lambda r: r.update(anchor={"metadata": {"serial": ""}}), "anchor_invalid"),
    (lambda r: r.update(anchor={"metadata": {"serial": 4}}), "anchor_invalid"),
    (lambda r: r.update(anchor=[]), "anchor_invalid"),
])
def test_result_rules_and_anchor_invalid_never_store_payload(tmp_path, mutation, code):
    f = generic_state(tmp_path)
    mutation(f.raw)
    with pytest.raises(ToolAccessError) as exc:
        f.invoke()
    assert exc.value.code == code
    assert rows(f, "tool_calls")[-1]["state"] == "failed"
    assert rows(f, "tool_fact_payloads") == rows(f, "tool_session_anchors") == []


def test_legal_gap_codes_preserved_without_inventing_registry(tmp_path):
    f = generic_state(tmp_path)
    f.raw["gaps"] = ["sample_missing"]
    assert f.invoke()["fact"]["gaps"] == ["sample_missing"]


def test_anchor_change_withholds_and_revokes_session(tmp_path):
    f = generic_state(tmp_path)
    first = f.invoke()["fact"]
    f.raw["anchor"]["metadata"]["serial"] = "serial-b"
    with pytest.raises(ToolAccessError) as exc:
        f.invoke()
    assert exc.value.code == "result_withheld"
    assert rows(f, "tool_calls")[-1]["state"] == "withheld"
    assert rows(f, "tool_sessions")[-1]["revoke_reason"] == "scope_changed"
    assert len(rows(f, "tool_fact_payloads")) == 1 and f.facts([first["fact_id"]])
    assert f.sent[-1][0][3]["target"]["anchor"] == {"metadata": {"serial": "serial-a"}}


@pytest.mark.parametrize("stage", [1, 2, 3])
@pytest.mark.parametrize("event", ["tool", "principal", "binding", "resource_type", "integration", "verification"])
def test_stage_revalidation_rejects_changes(tmp_path, stage, event):
    f = generic_state(tmp_path)
    def mutate(number):
        if number != stage:
            return
        if event == "tool":
            disable(f)
        elif event == "principal":
            f.state.sessions.revoke(f.session.token)
        elif event == "binding":
            change(f, "UPDATE resource_bindings SET revision=revision+1")
        elif event == "resource_type":
            change(f, "INSERT INTO resource_type_events SELECT type_revision,4,'revoked','admin','fresh','revoke',created_at "
                   "FROM resource_types WHERE type_id='synthetic.netdevice'")
        elif event == "integration":
            f.mcp.update(f.integration["id"], name="Changed", endpoint="http://fixture.invalid", credential=None,
                capabilities=[{"name": "interfaces", "version": "v1", "read_only": True}], enabled=True,
                scopes=[{"resource_type": "synthetic.netdevice@1", "match": {"device": None, "site": None}}],
                expected_revision=f.integration["revision"],
                actor_id="admin", reason="change", request_id="change-provider")
        else:
            # New immutable verification with a changed actual dispatch path.
            f.mcp.verify(f.integration["id"], actor_id="admin", reason="verify", request_id="reverify",
                probe=lambda *_: {"status": "ok", "capabilities": [{"name": "interfaces", "version": "v1",
                    "read_only": True, "mutation": False, "path": "/changed"}]})
    f.before_stage = mutate
    with pytest.raises(ToolAccessError) as exc:
        f.invoke()
    expected = {"tool": "tool_not_allowed", "principal": "principal_revoked", "binding": "scope_changed",
                "resource_type": "scope_changed", "integration": "integration_changed", "verification": "verification_changed"}
    assert exc.value.code == ("result_withheld" if stage == 3 else expected[event])
    assert len(f.sent) == (1 if stage == 3 else 0)
    assert rows(f, "tool_fact_payloads") == []


@pytest.mark.parametrize("event", ["permission", "expired", "deleted", "foreign", "different_session"])
def test_accepted_facts_rechecks_current_reader_and_context(tmp_path, event):
    f = generic_state(tmp_path)
    fact_id = f.invoke()["fact"]["fact_id"]
    principal, context_value = f.principal, f.context
    if event == "permission":
        change(f, "UPDATE role_bindings SET active=0 WHERE role='sre'")
    elif event == "expired":
        with f.state.database.connect() as conn:
            f.state.now[0] = f.chats.metadata_in(conn, f.principal.actor_id, f.chat_id)["expires_at"]
    elif event == "deleted":
        f.chats.delete(f.principal.actor_id, f.chat_id, idempotency_key="delete")
        assert rows(f, "tool_fact_payloads") == []
    elif event == "foreign":
        other = f.state.session("bob")
        principal = ToolPrincipal("user", other.actor.actor_id, token_hash(other.token))
    else:
        context_value = replace(f.context, context_id="chat-1")
    assert f.facts([fact_id], principal=principal, context_value=context_value) == []
    assert rows(f, "tool_calls")[-1]["state"] == "fetched"


@pytest.mark.parametrize("revision", ["unregistered@1", "get_service_topology@1", "netdev_interfaces"])
def test_unregistered_revision_revokes_old_grant_and_audits_canonical_name(tmp_path, revision):
    f = generic_state(tmp_path)
    # Simulate a retained old grant, not a new issuance path or fallback.
    with f.state.database.connect() as conn:
        conn.execute("DROP TRIGGER tool_grants_frozen")
        conn.execute("UPDATE tool_grants SET tool_revisions_json=? WHERE state='active'",
                     (json.dumps([revision]),))
    name, _, version = revision.partition("@")
    call = f.call()
    call.update(tool=name, tool_version=int(version or 1))
    with pytest.raises(ToolAccessError) as exc:
        f.invoke(call)
    assert exc.value.code == "tool_not_allowed" and f.sent == []
    assert rows(f, "tool_grants")[-1]["state"] == "revoked"
    denial = [r for r in rows(f, "admin_audit") if r["action"] == "tool_call_denied"][-1]
    assert json.loads(denial["after_json"])["tool_revision"] == name + "@" + str(call["tool_version"])
    assert json.loads(denial["after_json"])["reason"] == (
        "writer_not_ready" if revision == "get_service_topology@1" else "unregistered")


def test_cross_type_and_mutate_cannot_issue_or_call(tmp_path):
    f = generic_state(tmp_path)
    assert f.issue(("k8s_deployment_status@1",)) is None
    # MCP mutation is rejected at registration, before any retained draft.
    from apps.aiops_k8s_gateway.tool_registry import ToolRegistryError
    spec = specification()
    spec.update(tool_id="netdev_change", risk="mutate", action_display={"label": "Change", "description": "Change",
        "argument_fields": [], "impact_template": "Change interface"})
    with pytest.raises(ToolRegistryError) as exc:
        f.tools.register(specification=spec, **context(f.tools, "draft"))
    assert exc.value.code == "mutation_transport_closed"
    assert f.issue(("netdev_change@1",)) is None
    # Explicit corrupted legacy admission cannot bypass callback risk/type checks.
    with f.state.database.connect() as conn:
        conn.execute("DROP TRIGGER tool_grants_frozen")
        conn.execute("UPDATE tool_grants SET tool_revisions_json=? WHERE id=(SELECT id FROM tool_grants ORDER BY issued_at DESC LIMIT 1)",
                     (json.dumps(["k8s_deployment_status@1", "netdev_change@1"]),))
    for tool in ("k8s_deployment_status", "netdev_change"):
        call = f.call()
        call["tool"] = tool
        with pytest.raises(ToolAccessError) as exc:
            f.invoke(call)
        assert exc.value.code in {"tool_not_allowed", "capability_denied"}
    assert f.sent == []


@pytest.mark.parametrize("point", ["payload", "anchor", "audit"])
def test_tx_b_storage_failure_rolls_back_payload_anchor_budget_and_fetched(tmp_path, point):
    f = generic_state(tmp_path)
    table, condition = {"payload": ("tool_fact_payloads", "1"), "anchor": ("tool_session_anchors", "1"),
                        "audit": ("admin_audit", "NEW.action='tool_call_fetched'")}[point]
    change(f, f"CREATE TRIGGER reject_storage BEFORE INSERT ON {table} WHEN {condition} "
              "BEGIN SELECT RAISE(ABORT,'storage unavailable'); END")
    with pytest.raises(ToolAccessError) as exc:
        f.invoke()
    assert exc.value.code == "audit_unavailable"
    assert rows(f, "tool_fact_payloads") == rows(f, "tool_session_anchors") == []
    assert rows(f, "tool_calls")[-1]["state"] == "admitted"
    assert rows(f, "tool_grants")[-1]["result_bytes_used"] == 0


def test_mcp_timeout_is_failed_and_never_pending(tmp_path):
    f = generic_state(tmp_path)
    def fail():
        raise TimeoutError("sensitive network details")
    f.after_send = fail
    with pytest.raises(ToolAccessError) as exc:
        f.invoke()
    assert exc.value.code == "integration_unavailable"
    assert rows(f, "tool_calls")[-1]["state"] == "failed"
    assert rows(f, "tool_fact_payloads") == []


@pytest.mark.parametrize("stage", [1, 2, 3])
def test_environment_change_revokes_session_at_each_stage(tmp_path, stage):
    f = tool_state(tmp_path)
    f.before_stage = lambda number: change(f, "UPDATE clusters SET environment='test'") if number == stage else None
    with pytest.raises(ToolAccessError) as exc:
        f.invoke()
    assert exc.value.code == ("result_withheld" if stage == 3 else "scope_changed")
    assert rows(f, "tool_sessions")[0]["revoke_reason"] == "scope_changed"
    assert rows(f, "tool_fact_payloads") == []


def test_cross_type_callback_rejected_even_when_old_grant_lists_tool(tmp_path):
    f = generic_state(tmp_path)
    with f.state.database.connect() as conn:
        conn.execute("DROP TRIGGER tool_grants_frozen")
        conn.execute("UPDATE tool_grants SET tool_revisions_json=? WHERE state='active'",
                     (json.dumps(["k8s_deployment_status@1"]),))
    call = f.call()
    call["tool"] = "k8s_deployment_status"
    with pytest.raises(ToolAccessError) as exc:
        f.invoke(call)
    assert exc.value.code == "tool_not_allowed" and f.sent == []


def test_enabled_mutate_builtin_still_cannot_issue_or_dispatch(tmp_path):
    f = generic_state(tmp_path)
    registry, spec = governed_registry(f.tools)
    current = approve(registry, spec)
    registry.transition(current["tool_revision"], state="enabled", expected_seq=2, **context(registry))
    assert f.issue(("netdev_change@1",)) is None
    with f.state.database.connect() as conn:
        conn.execute("DROP TRIGGER tool_grants_frozen")
        conn.execute("UPDATE tool_grants SET tool_revisions_json=? WHERE state='active'",
                     (json.dumps(["netdev_change@1"]),))
    call = f.call()
    call["tool"] = "netdev_change"
    with pytest.raises(ToolAccessError) as exc:
        f.invoke(call)
    assert exc.value.code == "tool_not_allowed" and f.sent == []


def test_output_integer_uses_json_number_semantics(tmp_path):
    spec = specification()
    spec["output_schema"]["properties"]["items"]["items"]["properties"]["value"] = {"type": "integer"}
    f = generic_state(tmp_path, spec_changes=spec)
    f.raw["data"]["items"][0]["value"] = 1.0
    assert f.invoke()["fact"]["data"]["items"][0]["value"] == 1.0


def test_missing_payload_never_becomes_accepted_fact(tmp_path):
    f = generic_state(tmp_path)
    fact_id = f.invoke()["fact"]["fact_id"]
    change(f, "DELETE FROM tool_fact_payloads")
    assert f.facts([fact_id]) == []
    assert rows(f, "tool_calls")[-1]["state"] == "fetched"


def test_provider_ambiguous_owner_during_io_withholds_original_binding(tmp_path):
    f = generic_state(tmp_path)
    def another_owner():
        other = f.mcp.create(name="Second Provider", endpoint="http://second.invalid", credential=None,
            capabilities=[{"name": "interfaces", "version": "v1", "read_only": True}],
            scopes=[{"resource_type": "synthetic.netdevice@1", "match": {"device": None, "site": None}}],
            enabled=True, actor_id="admin", reason="fixture", request_id="create-second")
        f.mcp.verify(other["id"], actor_id="admin", reason="verify", request_id="verify-second",
            probe=lambda *_: {"status": "ok", "capabilities": [{"name": "interfaces", "version": "v1",
                "read_only": True, "mutation": False, "path": "/interfaces"}]})
    f.after_send = another_owner
    with pytest.raises(ToolAccessError) as exc:
        f.invoke()
    assert exc.value.code == "result_withheld"
    assert len(f.sent) == 1 and rows(f, "tool_fact_payloads") == []
    assert rows(f, "tool_calls")[-1]["error_code"] == "integration_unavailable"
