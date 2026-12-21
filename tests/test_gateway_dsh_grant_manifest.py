"""G2-6 grant boundary via registration, Skill and Chat public interfaces."""
import copy
import itertools
import json
from types import SimpleNamespace

import pytest

from apps.aiops_k8s_gateway.dsh_chat import DshChat
from apps.aiops_k8s_gateway.skill_registry import SkillRegistry
from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolLimits
from dsh_resource_target_fixtures import runtime_client
from test_gateway_dsh_chat import Runtime, start
from test_gateway_tool_access_generic import generic_state
from test_gateway_tool_registry import approve, context, specification, governed_registry
from tool_access_fixtures import rows


def manifest_scene(tmp_path):
    f = generic_state(tmp_path)
    ids = itertools.count(10000)
    f.skills = SkillRegistry(f.state.database, clock=lambda: f.state.now[0],
        id_factory=lambda: f"skill-grant-{next(ids)}")
    class Native(Runtime):
        def submit(self, native_id, payload):
            # Mirror the HTTP boundary: the grant is validated separately from RuntimeInput.
            from aiops.contracts.dsh import validate
            payload = dict(payload)
            if "tool_grant" in payload:
                validate("DshToolGrant", payload.pop("tool_grant"))
            return super().submit(native_id, payload)
    native = Native()
    native.epoch = f.health["runtime_epoch"]
    native.health = lambda **_: copy.deepcopy(f.health)
    client, opener = runtime_client(native)  # Real submit, validation, signing; only opener replaced.
    f.runtime, f.opener = native, opener
    f.access = ToolAccess(f.state.database, f.state.reads, f.registry, lambda **_: f.read_manifest(), client.health,
        {"chat": lambda *_: None},
        authorization=f.state.authorization, chats=f.chats, mcp=f.mcp, skills=f.skills,
        clock=lambda: f.state.now[0], handle_factory=lambda: f"cap-{next(ids):039d}",
        id_factory=lambda: f"grant-{next(ids)}", limits=ToolLimits())
    f.chat = f.chats.create(f.session.actor.actor_id, engine="dsh", idempotency_key="manifest-chat")["id"]
    f.chat_core = DshChat(f.state.database, f.chats, f.state.reads, client,
        lambda: native.digest, authorization=f.state.authorization, process_epoch="g26",
        tool_access=f.access, clock=lambda: f.state.now[0],
        model_status=lambda _: {"readiness": "ready", "context_window_tokens": 65536, "configuration_revision": native.model_revision,
            "runtime": {"state": "ready", "active_model_revision": native.model_revision,
                        "runtime_epoch": native.epoch}})
    payload = start(f.scope.deployment_target_id)
    payload.pop("query_type")
    f.submit = lambda: f.chat_core.submit_input(f.session, f.chat, payload, request_id="g26-start")
    def dynamic(snapshot=None):
        snapshot = f.access.grant_snapshot(f.scope, actor_id=f.session.actor.actor_id, request_id="snapshot") if snapshot is None else snapshot
        import time
        stage = f.access.prepare_phase("grant_issue", None, time.monotonic() + 12)
        with f.state.database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return f.access.issue_grant_in(conn, stage, principal=f.principal, scope=f.scope,
                context_kind="chat", context_id=f.chat_id, native_id="native-generic",
                issuing_input_id=f"issue-{next(ids)}", provider_snapshot=snapshot)
    f.dynamic = dynamic
    return f


def add_skill(f, *, name="接口读取", instruction="Read the device", workflow=None, requirements=True, scope=None):
    kwargs = dict(actor_id="admin", reason="fixture", request_id="skill")
    req = [{"integration_id": f.integration["id"], "integration_revision": f.integration["revision"],
            "name": "interfaces", "version": "v1"}] if requirements else []
    skill = f.skills.create(name=name, instruction=instruction, workflow=workflow or ["Read interfaces", "Explain gaps"],
        scopes=scope or [{"resource_type": f.scope.resource_type_revision, "match": {"device": None, "site": None}}],
        required_mcp=req, **kwargs)
    f.skills.set_enabled(skill["id"], version=1, expected_active_version=None,
                         mcp_integrations=f.mcp.list(), **kwargs)
    return skill


def add_tool(f, tool_id, **changes):
    spec = {**specification(), "tool_id": tool_id, **changes}
    current = approve(f.tools, spec)
    return f.tools.transition(current["tool_revision"], state="enabled", expected_seq=2, **context(f.tools))


def test_issue_dynamic_complete_manifest_sorted_exact_revision_and_frozen_skills(tmp_path):
    f = manifest_scene(tmp_path)
    add_tool(f, "aaa_interfaces")
    add_tool(f, "zzz_interfaces")
    skill = add_skill(f)
    # Draft and wrong-resource revisions never enter the grant.
    f.tools.register(specification={**specification(), "tool_id": "draft_interfaces"}, **context(f.tools, "draft"))
    f.submit()
    posts = [req for req in f.opener.calls if req.method == "POST"]
    assert len(posts) == 1
    wire = json.loads(posts[0].data)
    grant = wire["tool_grant"]
    assert wire["facts"] == [] and posts[0].get_header("X-aiops-signature")
    assert [t["name"] for t in grant["tools"]] == ["aaa_interfaces", "netdev_interfaces", "zzz_interfaces"]
    for tool in grant["tools"]:
        assert tool == {"name": tool["name"], "version": 1, "description": specification()["description"],
                        "input_schema": specification()["input_schema"]}
    assert grant["skills"] == [{"name": skill["id"] + "-v1", "description": "接口读取",
                                "content": "Read the device\n\n1. Read interfaces\n2. Explain gaps"}]
    row = rows(f, "tool_grants")[-1]
    bindings = json.loads(row["provider_bindings_json"])
    assert set(bindings) == {name + "@1" for name in ("aaa_interfaces", "netdev_interfaces", "zzz_interfaces")}
    assert all(b["verification_id"] and len(b["verification_digest"]) == 64 for b in bindings.values())
    assert json.loads(row["skill_set_json"]) == grant["skills"]
    assert row["max_calls"] == grant["max_calls"] == 24
    assert row["max_result_bytes"] == grant["max_result_bytes"] == 96 * 1024
    before = len(f.opener.calls)
    grants_before = len(rows(f, "tool_grants"))
    f.submit()  # Existing idempotency result is returned, no new snapshot/dispatch/grant.
    assert len(f.opener.calls) == before and len(rows(f, "tool_grants")) == grants_before


@pytest.mark.parametrize("change", ["owner", "verification", "revision"])
def test_issue_revalidates_snapshot_inside_transaction_without_switching_provider(tmp_path, change):
    f = manifest_scene(tmp_path)
    snapshot = f.access.grant_snapshot(f.scope, actor_id=f.session.actor.actor_id, request_id="before")
    if change == "owner":
        other = f.mcp.create(name="Other", endpoint="http://other.invalid", credential=None,
            capabilities=[{"name": "interfaces", "version": "v1", "read_only": True}],
            scopes=f.integration["scopes"], enabled=True, actor_id="admin", reason="second", request_id="second")
        f.mcp.verify(other["id"], actor_id="admin", reason="verify", request_id="verify-second",
            probe=lambda *_: {"status": "ok", "capabilities": [{"name": "interfaces", "version": "v1",
                "read_only": True, "mutation": False, "path": "/other"}]})
    elif change == "verification":
        f.mcp.verify(f.integration["id"], actor_id="admin", reason="new path", request_id="verify-new",
            probe=lambda *_: {"status": "ok", "capabilities": [{"name": "interfaces", "version": "v1",
                "read_only": True, "mutation": False, "path": "/new"}]})
    else:
        f.mcp.update(f.integration["id"], expected_revision=f.integration["revision"], name="Changed",
                     endpoint=f.integration["endpoint"], credential=None, capabilities=f.integration["capabilities"],
                     scopes=f.integration["scopes"], enabled=True, actor_id="admin", reason="change", request_id="change")
    before = len(rows(f, "tool_grants"))
    assert f.dynamic(snapshot) is None and len(rows(f, "tool_grants")) == before
    audit = [row for row in rows(f, "admin_audit") if row["action"] == "tool_grant_denied"][-1]
    assert audit["result"] == {"owner": "integration_unavailable", "verification": "verification_changed",
                               "revision": "integration_changed"}[change]


@pytest.mark.parametrize("boundary,reason", [("tools", "tool_count_exceeded"), ("skills", "skill_count_exceeded"),
    ("content", "skill_content_bytes_exceeded"), ("skill_description", "skill_description_bytes_exceeded")])
def test_issue_limit_rejects_entire_manifest_with_specific_audit_no_truncation(tmp_path, boundary, reason):
    f = manifest_scene(tmp_path)
    if boundary == "tools":
        for i in range(16):
            add_tool(f, f"tool_{i:02}")
    elif boundary == "skills":
        for _ in range(9):
            add_skill(f)
    elif boundary == "content":
        add_skill(f, instruction="汉" * 6000)
    elif boundary == "skill_description":
        add_skill(f, name="汉" * 100)
    before = len(rows(f, "tool_grants"))
    assert f.dynamic() is None
    assert len(rows(f, "tool_grants")) == before
    audit = [r for r in rows(f, "admin_audit") if r["action"] == "tool_grant_denied"][-1]
    assert audit["result"] == "tool_set_too_large" and json.loads(audit["after_json"])["reason"] == reason


def test_issue_cross_type_excluded_and_snapshot_releases_transaction(tmp_path):
    f = manifest_scene(tmp_path)
    # A new owner appearing after snapshot must invalidate it, covered above. Before snapshot it is excluded.
    snapshot = f.access.grant_snapshot(f.scope, actor_id=f.session.actor.actor_id, request_id="outside")
    with f.state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")  # snapshot holds no transaction/connection lock
        assert snapshot["interfaces"]["verification_id"]
    other_type = {**specification(), "tool_id": "different_type", "resource_types": ["k8s.deployment@1"],
                  "provider_kind": "builtin", "provider_ref": {"adapter": "k8s.deployment_status", "adapter_version": 1}}
    current = approve(f.tools, other_type)
    f.tools.transition(current["tool_revision"], state="enabled", expected_seq=2, **context(f.tools))
    grant = f.dynamic()
    assert grant is not None, rows(f, "admin_audit")[-3:]
    assert [t["name"] for t in grant["tools"]] == ["netdev_interfaces"]


def test_issue_exact_count_and_utf8_content_limits_are_not_truncated(tmp_path):
    f = manifest_scene(tmp_path)
    for i in range(15):
        add_tool(f, f"boundary_{i:02}")
    for _ in range(7):
        add_skill(f)
    # 8,000 instruction chars plus numbered workflow, exact 16 KiB UTF-8.
    skill = add_skill(f, instruction="a" * 8000, workflow=["b" * 1000] * 7 + ["c" * 350])
    # Adjust through a new public version; keep the active version's instruction/workflow immutable.
    kwargs = dict(actor_id="admin", reason="boundary", request_id="boundary")
    workflow = ["b" * 1000] * 7 + ["c" * 350]
    prefix = "a" * 8000
    body = prefix + "\n\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(workflow, 1))
    remaining = 16 * 1024 - len(body.encode())
    workflow.append("d" * (remaining - len("\n9. ")))
    # Each workflow step is at most 1000 characters.
    assert len(workflow[-1]) <= 1000
    f.skills.create_version(skill["id"], instruction=prefix, workflow=workflow,
        scopes=f.integration["scopes"], required_mcp=[], **kwargs)
    f.skills.set_enabled(skill["id"], version=2, expected_active_version=1,
                         mcp_integrations=f.mcp.list(), **kwargs)
    grant = f.dynamic()
    assert len(grant["tools"]) == 16 and len(grant["skills"]) == 8
    assert len(grant["skills"][-1]["content"].encode()) == 16 * 1024
    assert len(json.loads(rows(f, "tool_grants")[-1]["skill_set_json"])) == 8


def test_issue_enabled_mutation_excluded_without_provider_execution(tmp_path):
    f = manifest_scene(tmp_path)
    registry, spec = governed_registry(f.tools)
    spec["tool_id"] = "mutating_read_name"
    value = approve(registry, spec)
    registry.transition(value["tool_revision"], state="enabled", expected_seq=2, **context(registry))
    assert [t["name"] for t in f.dynamic()["tools"]] == ["netdev_interfaces"]


def test_issue_current_ambiguous_owner_omits_tool_and_dependent_skill(tmp_path):
    f = manifest_scene(tmp_path)
    add_skill(f)
    other = f.mcp.create(name="Other", endpoint="http://other.invalid", credential=None,
        capabilities=[{"name": "interfaces", "version": "v1", "read_only": True}],
        scopes=f.integration["scopes"], enabled=True, actor_id="admin", reason="second", request_id="second")
    f.mcp.verify(other["id"], actor_id="admin", reason="verify", request_id="verify-second",
        probe=lambda *_: {"status": "ok", "capabilities": [{"name": "interfaces", "version": "v1",
            "read_only": True, "mutation": False, "path": "/other"}]})
    assert f.access.grant_snapshot(f.scope, actor_id=f.session.actor.actor_id, request_id="ambiguous") == {}
    assert f.dynamic() is None
    with f.state.database.connect() as conn:
        assert f.skills.dsh_skills_in(conn, scope={"resource_type": f.scope.resource_type_revision,
            "identity": f.scope.identity}, provider_bindings={}) == []


def test_issue_same_verification_survives_snapshot_and_dto_name_overflow_is_audited(tmp_path):
    f = manifest_scene(tmp_path)
    snapshot = f.access.grant_snapshot(f.scope, actor_id=f.session.actor.actor_id, request_id="same")
    f.mcp.verify(f.integration["id"], actor_id="admin", reason="same", request_id="verify-same",
        probe=lambda *_: {"status": "ok", "capabilities": [{"name": "interfaces", "version": "v1",
            "read_only": True, "mutation": False, "path": "/interfaces"}]})
    assert f.dynamic(snapshot) is not None
    registry = SkillRegistry(f.state.database, clock=lambda: f.state.now[0], id_factory=lambda: "skill-" + "a" * 100)
    kwargs = dict(actor_id="admin", reason="fixture", request_id="name-limit")
    item = registry.create(name="Long stable id", instruction="Read", workflow=[],
        scopes=f.integration["scopes"], required_mcp=[], **kwargs)
    registry.set_enabled(item["id"], version=1, expected_active_version=None, mcp_integrations=f.mcp.list(), **kwargs)
    before = len(rows(f, "tool_grants"))
    assert f.dynamic() is None and len(rows(f, "tool_grants")) == before
    audit = [r for r in rows(f, "admin_audit") if r["action"] == "tool_grant_denied"][-1]
    assert audit["result"] == "tool_set_too_large"
    assert json.loads(audit["after_json"])["reason"] == "skill_name_length_exceeded"


def test_issue_transport_budget_rejects_whole_grant_and_audits_bytes(tmp_path):
    from aiops.contracts.dsh import MAX_MESSAGE_INPUT_BYTES
    f = manifest_scene(tmp_path)
    snapshot = f.access.grant_snapshot(f.scope, actor_id=f.session.actor.actor_id, request_id="transport")
    stage = f.access.stage_snapshot()
    before = len(rows(f, "tool_grants"))
    with f.state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        grant = f.access.issue_grant_in(conn, stage, principal=f.principal, scope=f.scope,
            context_kind="chat", context_id=f.chat_id, native_id="native-generic", issuing_input_id="transport-limit",
            provider_snapshot=snapshot, runtime_input={"content": "x" * MAX_MESSAGE_INPUT_BYTES})
    assert grant is None and len(rows(f, "tool_grants")) == before
    audit = [r for r in rows(f, "admin_audit") if r["action"] == "tool_grant_denied"][-1]
    assert json.loads(audit["after_json"])["reason"] == "grant_transport_bytes_exceeded"


def test_issue_name_collision_audits_and_preserves_existing_grant_then_version_switches(tmp_path):
    from apps.aiops_k8s_gateway.tool_access import ToolAccessError
    f = manifest_scene(tmp_path)
    prior = f.dynamic()
    assert prior and [tool['version'] for tool in prior['tools']] == [1]
    add_tool(f, 'netdev_interfaces', version=2)
    before = {table: rows(f, table) for table in ('tool_sessions', 'tool_grants', 'tool_calls')}
    snapshot = f.access.grant_snapshot(f.scope, actor_id=f.session.actor.actor_id, request_id='collision')
    with f.state.database.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        with pytest.raises(ToolAccessError) as denied:
            f.access.issue_grant_in(conn, f.access.stage_snapshot(), principal=f.principal, scope=f.scope,
                context_kind='chat', context_id=f.chat_id, native_id='native-generic',
                issuing_input_id='collision-input', provider_snapshot=snapshot)
        assert denied.value.code == 'tool_set_too_large'
    assert {table: rows(f, table) for table in before} == before
    audit = [row for row in rows(f, 'admin_audit') if row['action'] == 'tool_grant_denied'][-1]
    assert audit['result'] == 'tool_set_too_large'
    assert json.loads(audit['after_json'])['reason'] == 'tool_name_collision'
    old = f.tools.get('netdev_interfaces@1')
    f.tools.transition(old['tool_revision'], state='disabled', expected_seq=old['seq'], **context(f.tools))
    fresh = f.dynamic()
    assert [(t['name'], t['version']) for t in fresh['tools']] == [('netdev_interfaces', 2)]
    assert fresh['capability'] != prior['capability']
    assert rows(f, 'tool_grants')[-2]['state'] == 'revoked'
    assert rows(f, 'tool_grants')[-1]['state'] == 'active'


@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize('over_limit', [False, True])
def test_chat_submit_name_collision_rejects_before_runtime_and_preserves_authorization(tmp_path, existing, over_limit):
    from apps.aiops_k8s_gateway.dsh_chat import DshChatError
    from test_gateway_dsh_tool_access import continuation
    f = manifest_scene(tmp_path)
    if existing:
        f.submit()
    add_tool(f, 'netdev_interfaces', version=2)
    if over_limit:
        for index in range(15):
            add_tool(f, f'sensor_read_{index}')
    before = {table: rows(f, table) for table in ('tool_sessions', 'tool_grants', 'tool_calls')}
    posts = [req for req in f.opener.calls if req.method == 'POST']
    if existing:
        value = continuation(SimpleNamespace(core=f.chat_core, session=f.session, chat_id=f.chat), 'collision-next')
    else:
        value = start(f.scope.deployment_target_id)
        value.pop('query_type')
    with pytest.raises(DshChatError) as denied:
        f.chat_core.submit_input(f.session, f.chat, value, request_id='collision-submit')
    assert denied.value.code == 'tool_set_too_large'
    assert denied.value.submission['admission'] == 'rejected'
    assert [req for req in f.opener.calls if req.method == 'POST'] == posts
    assert {table: rows(f, table) for table in before} == before
    rejected = rows(f, 'dsh_chat_inputs')[-1]
    assert rejected['admission'] == 'rejected' and rejected['error_code'] == 'tool_set_too_large'
    assert not [row for row in rows(f, 'dsh_chat_inputs') if row['admission'] == 'reserved']
    audit = [row for row in rows(f, 'admin_audit') if row['action'] == 'tool_grant_denied'][-1]
    assert audit['result'] == 'tool_set_too_large'
    assert json.loads(audit['after_json'])['reason'] == 'tool_name_collision'
    # The exact rejected request remains idempotent and never falls back to a tool-less input.
    repeat, created = f.chat_core.submit_input(f.session, f.chat, value, request_id='collision-repeat')
    assert not created and repeat == denied.value.submission
    assert [req for req in f.opener.calls if req.method == 'POST'] == posts


def test_governed_outcome_not_issued_dynamically_or_explicitly(tmp_path):
    f = manifest_scene(tmp_path)
    registry, _ = governed_registry(f.tools)
    assert registry.get("governed_outcome@1")["state"] == "approved"
    grant = f.dynamic()
    assert grant is not None, rows(f, "admin_audit")[-3:]
    assert [tool["name"] for tool in grant["tools"]] == ["netdev_interfaces"]
    assert f.issue(("governed_outcome@1",)) is None
    # Dynamic issue superseded the fixture's older capability; use its real handle.
    f.grant = f.issue()
    assert f.grant is not None
    call = f.call()
    call["tool"] = "governed_outcome"
    from apps.aiops_k8s_gateway.tool_access import ToolAccessError
    with pytest.raises(ToolAccessError) as error:
        f.invoke(call)
    assert error.value.code == "tool_not_allowed" and f.sent == []
