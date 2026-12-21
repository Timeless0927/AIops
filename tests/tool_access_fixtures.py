"""Real Gateway/Registry/Command owners with controlled context and runtime seams."""
import itertools
import hashlib
import json
from types import SimpleNamespace

from apps.aiops_k8s_gateway import incident  # register the payload FK owner migration
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.dsh_profile import DshProfileAdmission
from apps.aiops_k8s_gateway.gateway_db import token_hash
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolAccessError, ToolLimits, ToolPrincipal
from aiops.contracts.dsh_tool_proxy import TOOL_K8S_DEPLOYMENT_STATUS_REVISION
from dsh_gateway_fixtures import gateway_state
from test_dsh_plugin_registry import _approved_registry


def tool_state(tmp_path, *, limits=None, state=None, id_factory=None):
    state = state or gateway_state(tmp_path)
    _, registry, source, _ = _approved_registry(tmp_path)
    plugin = registry.list_plugins()[0]
    snapshot = registry.resolve_admission([{"plugin_id": plugin["id"], "version": "1.2.0",
                                            "expected_revision": plugin["versions"][0]["revision_hash"]}])
    manifest = tmp_path / "tool-profile.json"
    manifest.write_text(json.dumps({"profile_digest": "a" * 64, "admission_snapshot": snapshot}))
    admission = DshProfileAdmission(str(manifest), registry)
    ids = itertools.count(1)
    fixture = SimpleNamespace(state=state, registry=registry, source=source, manifest=manifest,
        health={"tool_proxy": "alive", "ready": True, "runtime_epoch": "runtime-1", "profile_digest": "a" * 64},
        contexts={"chat-1": "native-1"}, stage_number=0, before_stage=None)
    def context_check(conn, context):
        assert conn.in_transaction
        if fixture.contexts.get(context.context_id) != context.native_id:
            raise ToolAccessError("context_inactive")
    def read_manifest(**budget):
        fixture.stage_number += 1
        if fixture.before_stage:
            fixture.before_stage(fixture.stage_number)
        return admission.read_manifest(**budget)
    chats = ChatSessions(state.database, clock=lambda: state.now[0], id_factory=lambda: "chat-1")
    chats.create(state.users["alice"], idempotency_key="chat-1", engine="dsh")
    fixture.read_manifest = read_manifest
    fixture.build = lambda reads=None, runtime_health=None: ToolAccess(
        state.database, reads or state.reads, registry, read_manifest,
        runtime_health or (lambda **_: dict(fixture.health)), {"chat": context_check, "investigation": context_check},
        authorization=state.authorization, chats=chats, mcp=MCPRegistry(state.database), clock=lambda: state.now[0], handle_factory=lambda: f"cap-{next(ids):039d}",
        id_factory=id_factory or (lambda: f"tool-{next(ids)}"), limits=limits or ToolLimits())
    fixture.core = fixture.build()
    fixture.session = state.session()
    fixture.scope = state.authorization.authorize_resource_read(fixture.session, state.target_id, request_id="tool-authorize")
    fixture.principal = ToolPrincipal("user", fixture.session.actor.actor_id, token_hash(fixture.session.token))
    def issue(*, principal=None, scope=None, context_id="chat-1", native_id="native-1", context_kind="chat"):
        if context_kind == "chat":
            ChatSessions(state.database, clock=lambda: state.now[0], id_factory=lambda: context_id).create(
                state.users["alice"], idempotency_key=context_id, engine="dsh")
        stage = fixture.core.prepare_phase('grant_issue', None, __import__("time").monotonic() + 12)
        with state.database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return fixture.core.issue_grant_in(conn, stage, principal=principal or fixture.principal,
                scope=scope or fixture.scope, context_kind=context_kind, context_id=context_id,
                native_id=native_id, issuing_input_id=f"input-{next(ids)}", tools=(TOOL_K8S_DEPLOYMENT_STATUS_REVISION,))
    fixture.issue = issue
    fixture.grant = issue()
    assert fixture.grant is not None
    fixture.stage_number = 0
    fixture.request_ids = itertools.count(1)
    def call(**changes):
        parent = issuing_input(fixture, {"capability": changes.get("capability", fixture.grant["capability"])})
        return {"capability": fixture.grant["capability"], "native_id": "native-1",
                # Unknown-capability tests still carry an otherwise valid parent identity.
                "input_operation_id": parent or issuing_input(fixture, fixture.grant),
                "request_id": f"{next(fixture.request_ids):032x}", "tool_call_id": "call_1",
                "tool": "k8s_deployment_status", "tool_version": 1, "arguments": {}, **changes}
    fixture.call = call
    fixture.invoke = lambda call=None: fixture.core.invoke(call or fixture.call(), transport_key_id="callback-key",
        transport_epoch="runtime-1", http_request_id="tool-http")
    return fixture


def rows(fixture, table):
    with fixture.state.database.connect() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM " + table)]


def issuing_input(fixture, grant):
    """Test producer uses the input that actually issued this exact grant."""
    with fixture.state.database.connect() as conn:
        row = conn.execute("SELECT issuing_input_id FROM tool_grants WHERE handle_sha256=?",
            (hashlib.sha256(grant["capability"].encode()).hexdigest(),)).fetchone()
        return row[0] if row else None


def query_count(fixture):
    with fixture.state.database.connect() as conn:
        return conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0]


def change(fixture, sql):
    with fixture.state.database.connect() as conn:
        conn.execute(sql)


def revoke_plugin(fixture):
    plugin = fixture.registry.list_plugins()[0]
    fixture.registry.set_approval(plugin["id"], "1.2.0", approved=False,
        expected_revision=plugin["versions"][0]["revision_hash"], actor_id="reviewer", reason="revoke", request_id="revoke-plugin")


def switch_profile(fixture):
    value = json.loads(fixture.manifest.read_text())
    value["profile_digest"] = "b" * 64
    fixture.manifest.write_text(json.dumps(value))
    fixture.health["profile_digest"] = "b" * 64


def reads_with_wait(fixture, wait):
    state = fixture.state
    return ResourceReads(state.database, state.authorization, state.commands,
                         clock=lambda: state.now[0], wait_for_result=wait)
