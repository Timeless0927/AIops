"""Synthetic skill assembled through public Gateway owners and real network I/O."""
from contextlib import ExitStack
import importlib.util
import itertools
import json
from pathlib import Path
import secrets
import ssl
import threading
import time
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.gateway_tool_callback import GatewayToolCallback
from apps.aiops_dsh_runtime.tool_gate import Admission
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.dsh_profile import DshProfileAdmission
from apps.aiops_k8s_gateway.dsh_plugin_registry import DSHPluginRegistry
from apps.aiops_k8s_gateway.gateway_db import token_hash
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.resource_targets import ResourceTargets
from apps.aiops_k8s_gateway.resource_types import ResourceTypes
from apps.aiops_k8s_gateway.skill_registry import SkillRegistry
from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolAccessError, ToolContext, ToolLimits, ToolPrincipal
from apps.aiops_k8s_gateway.tool_callback_http import ToolCallbackHTTPServer
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry, ToolRegistryError
from dsh_gateway_fixtures import gateway_state
from test_dsh_runtime_https_native import certificates

FIXTURE = Path(__file__).with_name("fixtures") / "synthetic_netdevice"


def registrations():
    return json.loads((FIXTURE / "registrations.json").read_text())


def load_provider():
    spec = importlib.util.spec_from_file_location("synthetic_netdevice_provider", FIXTURE / "provider.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SyntheticProvider()


@pytest.fixture
def netdevice(tmp_path, monkeypatch):
    token = tmp_path / "internal-token"
    token.write_text("synthetic-test-token")
    monkeypatch.setenv("AIOPS_INTERNAL_TOKEN_FILE", str(token))
    with load_provider() as provider, ExitStack() as cleanup:
        yield build_netdevice(tmp_path, provider, cleanup=cleanup)


def build_netdevice(tmp_path, provider, *, cleanup):
    state = gateway_state(tmp_path)
    # Use current controlled time for short-lived grants on the real child.
    state.now[0] = time.time()
    spec = registrations()
    types = ResourceTypes(state.database, clock=lambda: state.now[0])
    value = types.register(specification=spec["resource_type"], actor_id=state.users["admin"],
        fresh_auth_ref="type-draft", reason="合成登记", request_id="type-draft")
    for phase in ("approved", "enabled"):
        value = types.transition(value["type_revision"], state=phase, expected_seq=value["seq"],
            actor_id=state.users["admin"], fresh_auth_ref="type-approval", reason=phase, request_id=phase)
    targets = ResourceTargets(state.database, state.catalog, clock=lambda: state.now[0])
    target = targets.register(resource_type=value["type_revision"], identity={"site": "lab", "hostname": "switch-a"},
        environment="test", service_id=state.service_id, actor_id=state.users["admin"],
        fresh_auth_ref="target-auth", reason="合成目标", request_id="target")
    scopes = [{"resource_type": value["type_revision"], "match": {"site": None, "hostname": None}}]
    mcp = MCPRegistry(state.database, clock=lambda: state.now[0])
    integration = mcp.create(name="Synthetic Netdevice", endpoint=provider.endpoint, credential=None,
        capabilities=[{"name": name, "version": "v1", "read_only": True}
                      for name in ("netdev_interfaces", "netdev_bounce_receipt")], scopes=scopes,
        enabled=True, actor_id=state.users["admin"], reason="登记合成Provider", request_id="mcp-create")
    verified = mcp.verify(integration["id"], actor_id=state.users["admin"], reason="verify", request_id="mcp-verify")
    tools = ToolRegistry(state.database, adapters={}, mcp=mcp, clock=lambda: state.now[0])
    admin = state.session("admin")
    for item in spec["tools"]:
        state.now[0] += .01
        state.sessions.mark_fresh(admin.token)
        if item["risk"] == "mutate":
            with pytest.raises(ToolRegistryError) as denied:
                tools.register(specification=item, session=admin, reason="合成工具", request_id=item["tool_id"])
            assert denied.value.code == "mutation_transport_closed"
            continue
        current = tools.register(specification=item, session=admin, reason="合成工具", request_id=item["tool_id"])
        state.now[0] += .01
        state.sessions.mark_fresh(admin.token)
        for phase in ("approved", "enabled"):
            current = tools.transition(current["tool_revision"], state=phase, expected_seq=current["seq"],
                session=admin, reason=phase, request_id=phase)
    skills = SkillRegistry(state.database, clock=lambda: state.now[0])
    skill = skills.create(name="Synthetic network inspection", instruction=(FIXTURE / "skill-bundle/SKILL.md").read_text(),
        workflow=["Read interfaces", "Report down interfaces"], scopes=scopes, required_mcp=[{
            "integration_id": integration["id"], "integration_revision": integration["revision"],
            "name": "netdev_interfaces", "version": "v1"}], actor_id=state.users["admin"],
        reason="合成技能", request_id="skill-create")
    skills.set_enabled(skill["id"], version=1, expected_active_version=None,
        mcp_integrations=mcp.list(), actor_id=state.users["admin"], reason="enable", request_id="skill-enable")
    package = json.loads((FIXTURE / "skill-bundle/package.json").read_text())
    index = {"format": 1, "title": {"en": "Synthetic network skills"}, "plugins": [{
        "name": package["name"], "description": package["description"], "author": "Synthetic fixture",
        "title": {"en": "Synthetic netdevice"}, "versions": [{"version": package["version"],
            "publishTimestamp": 1_800_000_000, "source": {"type": "git",
                "url": "https://synthetic.example.test/plugins", "commit": "b" * 40,
                "path": "synthetic-netdevice"}, "engines": {"dsh": "0.2.1-rc.2"}}]}]}
    plugins = DSHPluginRegistry(state.database, fetcher=lambda _url: json.dumps(index).encode())
    source = plugins.add_source(url="https://synthetic.example.test/index.json",
        actor_id=state.users["admin"], reason="合成包索引", request_id="source")
    plugins.refresh_source(source["id"], actor_id=state.users["admin"], reason="refresh", request_id="refresh")
    plugin = plugins.list_plugins()[0]
    revision = plugin["versions"][0]["revision_hash"]
    plugins.set_approval(plugin["id"], package["version"], approved=True, expected_revision=revision,
        actor_id=state.users["admin"], reason="批准合成包", request_id="plugin-approve")
    revision = plugins.list_plugins()[0]["versions"][0]["revision_hash"]
    snapshot = plugins.resolve_admission([{"plugin_id": plugin["id"], "version": package["version"],
        "expected_revision": revision}])
    manifest = tmp_path / "profile.json"
    manifest.write_text(json.dumps({"profile_digest": "a" * 64, "admission_snapshot": snapshot}))
    profile = DshProfileAdmission(str(manifest), plugins)
    session = state.session()
    principal = ToolPrincipal("user", session.actor.actor_id, token_hash(session.token))
    scope = state.authorization.authorize_resource_read(session, target["target_id"], request_id="authorize")
    chats = ChatSessions(state.database, clock=lambda: state.now[0])
    f = SimpleNamespace(state=state, target=target, provider=provider, spec=spec, mcp=mcp, integration=integration,
        verified=verified, tools=tools, admin=admin, scope=scope, session=session, principal=principal,
        chats=chats, contexts={}, health={"tool_proxy": "alive", "ready": True,
        "runtime_epoch": "netdev-epoch", "profile_digest": "a" * 64})

    def check_context(conn, context):
        if f.contexts.get(context.context_id) != context.native_id:
            raise ToolAccessError("context_inactive")
    f.core = ToolAccess(state.database, state.reads, plugins, profile.read_manifest, lambda **_: f.health,
        {"chat": check_context}, authorization=state.authorization, chats=chats, mcp=mcp, adapters={},
        skills=skills, clock=lambda: state.now[0], handle_factory=lambda: secrets.token_urlsafe(32),
        id_factory=lambda: "netdev-" + secrets.token_hex(16), limits=ToolLimits())
    ids = itertools.count(1)
    f.chat_id = chats.create(principal.actor_id, engine="dsh", idempotency_key="netdev")["id"]
    f.contexts[f.chat_id] = "bound"
    f.context = ToolContext("chat", f.chat_id, "bound", principal.actor_id,
        scope.deployment_target_id, scope.binding_fingerprint)

    def issue(tools=None, *, chat_id=None, native_id="bound"):
        chat_id = chat_id or f.chat_id
        f.contexts[chat_id] = native_id
        snapshot = f.core.grant_snapshot(scope, actor_id=principal.actor_id, request_id="grant-snapshot")
        phase = f.core.prepare_phase("grant_issue", None, time.monotonic() + 12)
        with state.database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return f.core.issue_grant_in(conn, phase, principal=principal, scope=scope,
                context_kind="chat", context_id=chat_id, native_id=native_id,
                issuing_input_id=f"input-{next(ids)}", tools=tools, provider_snapshot=snapshot)
    f.issue = issue
    f.grant = issue()
    assert f.grant is not None
    certificate, private = certificates(tmp_path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, private)
    key = Ed25519PrivateKey.generate()
    f.server = ToolCallbackHTTPServer(("0.0.0.0", 0), f.core, RequestVerifier({"netdev-key": key.public_key()},
        roles={"netdev-key": "dsh_tool_callback"}, permitted_roles={"dsh_tool_callback"}), tls_context=tls)
    f.thread = threading.Thread(target=f.server.serve_forever, daemon=True)
    f.thread.start()
    cleanup.callback(f.thread.join, 3)
    cleanup.callback(f.server.server_close)
    cleanup.callback(f.server.shutdown)
    f.callback = GatewayToolCallback(f"https://127.0.0.1:{f.server.server_port}", "netdev-key", key,
        ca_file=str(certificate), clock=time.time, nonce=lambda: secrets.token_hex(16))

    def call(*, arguments=None, tool="netdev_interfaces", epoch=None, **changes):
        from tool_access_fixtures import issuing_input
        request_id = secrets.token_hex(16)
        value = {"capability": f.grant["capability"], "native_id": "bound", "request_id": request_id,
            "input_operation_id": issuing_input(f, f.grant),
            "tool_call_id": "call-" + request_id, "tool": tool, "tool_version": 1,
            "arguments": {} if arguments is None else arguments, **changes}
        return f.callback.call(Admission(request_id, value), runtime_epoch=epoch or f.health["runtime_epoch"])
    f.call = call
    return f


def stored(f, table):
    with f.state.database.connect() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM " + table)]
