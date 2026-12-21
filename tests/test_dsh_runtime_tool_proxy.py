"""Runtime tool boundary through public admission, gate and transport APIs."""
from tool_access_fixtures import issuing_input
from dataclasses import replace
import http.client
import io
import itertools
import json
import threading
from email.message import Message
from urllib import error

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from aiops.contracts.dsh import canonical_json
from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.http import RuntimeHTTPServer
from apps.aiops_dsh_runtime.service import RuntimeErrorResponse, RuntimeService
from test_dsh_runtime_service import Adapter, DIGEST, input_for
from test_dsh_runtime_http import signed
from test_dsh_runtime_change_planning_service import planning_input
from apps.aiops_dsh_runtime.tool_gate import ToolCallGate, Admission, Rejection
from apps.aiops_dsh_runtime.gateway_tool_callback import GatewayToolCallback, ToolCallbackError
from dsh_tool_contract_fixtures import tool_fact as fact
from dsh_tool_native_fixtures import native_tools
from synthetic_netdevice_native import native_netdevice
from synthetic_netdevice_fixtures import netdevice


def grant(**changes):
    return {"capability": "A" * 43, "expires_at": "2099-01-01T00:00:00Z",
            "tools": [{"name": "k8s_deployment_status", "version": 1, "description": "Read Deployment status",
                       "input_schema": {"type": "object", "additionalProperties": False, "properties": {}}}],
            "skills": [],
            "max_calls": 8, "max_result_bytes": 131072, **changes}


@pytest.mark.parametrize("with_grant", [False, True])
def test_grant_optional_digest_and_native_prompt_exclude_capability(with_grant):
    adapter = Adapter()
    service = RuntimeService(adapter, verify_profile=lambda: DIGEST)
    value = input_for(service)
    kwargs = {"tool_grant": grant()} if with_grant else {}
    try:
        assert service.submit("native-1", value, **kwargs)[0] == 202
        assert service.submit("native-1", value, **kwargs)[0] == 200
        assert json.loads(adapter.dispatched[0][1]) == {
            "aiops_input_v1": True, "operation_id": value["operation_id"],
            "model_revision": value["model_revision"], "content": value["content"], "facts": value["facts"]}
        other = grant(capability="B" * 43) if with_grant else grant()
        with pytest.raises(RuntimeErrorResponse) as denied:
            service.submit("native-1", value, tool_grant=other)
        assert denied.value.code == "idempotency_conflict" and len(adapter.dispatched) == 1
    finally:
        service.close()


def test_grant_rejected_for_change_plan_before_native_io():
    adapter = Adapter()
    service = RuntimeService(adapter, verify_profile=lambda: DIGEST)
    with pytest.raises(RuntimeErrorResponse) as denied:
        service.submit("native-1", planning_input(service), tool_grant=grant())
    assert denied.value.status == 400 and denied.value.code == "invalid_request"
    assert adapter.queries == adapter.dispatched == []


@pytest.mark.parametrize("tool_grant", [None, {}, grant(max_calls=0)])
def test_grant_invalid_http_input_is_rejected_before_native_io(tool_grant):
    adapter = Adapter()
    service = RuntimeService(adapter, verify_profile=lambda: DIGEST)
    status, value = http_submit(service, {**input_for(service), "tool_grant": tool_grant})
    assert status == 400 and value["error"]["code"] == "invalid_request"
    assert adapter.queries == adapter.dispatched == []


def test_optional_grant_is_removed_before_legacy_validation():
    adapter = Adapter()
    service = RuntimeService(adapter, verify_profile=lambda: DIGEST)
    try:
        assert http_submit(service, {**input_for(service), "tool_grant": grant()})[0] == 202
        assert "tool_grant" not in json.loads(adapter.dispatched[0][1])
        assert grant()["capability"] not in adapter.dispatched[0][1]
    finally:
        service.close()


def http_submit(service, value):
    key = Ed25519PrivateKey.generate()
    server = RuntimeHTTPServer(("0.0.0.0", 0), service,
        RequestVerifier({"gateway": key.public_key()}, permitted_roles={"gateway"}), tls_context=None)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
    path, body = "/internal/v1/sessions/native-1/inputs", canonical_json(value)
    try:
        connection.request("POST", path, body=body, headers={"Content-Type": "application/json",
            **signed(key, "POST", path, body, epoch=service.runtime_epoch)})
        response = connection.getresponse()
        return response.status, json.load(response)
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        thread.join(2)


def notification(**changes):
    return {"requestId": "1" * 32, "sessionId": "native-1", "callId": "call_1",
            "hasParent": False, "name": "k8s_deployment_status", "version": 1, "args": {}, **changes}


def gate_for(**limits):
    ids = itertools.count(1)
    gate = ToolCallGate(request_id_factory=lambda: f"{next(ids):032x}")
    gate.bind("native-1", grant(**limits), input_operation_id="input-1")
    return gate


def test_gate_accepts_same_session_late_request_with_session_scoped_audit():
    gate = gate_for()
    first = gate.admit(notification(), now=0)
    gate.settle(first.request_id)
    late = gate.admit(notification(), now=0)
    assert isinstance(late, Admission) and late.request_id != first.request_id
    assert late.call["tool_call_id"] == first.call["tool_call_id"] == "call_1"
    assert late.call["native_id"] == "native-1"


@pytest.mark.parametrize("changes,code", [
    ({"sessionId": "other-session"}, "capability_denied"),
    ({"hasParent": True}, None), ({"name": "bash"}, "tool_not_allowed"),
    ({"requestId": "../bad"}, "invalid_request"), ({"args": "{}"}, "invalid_request"),
])
def test_gate_rejects_request_from_other_session(changes, code):
    value = gate_for().admit(notification(**changes), now=0)
    if code is None:
        assert isinstance(value, Admission)
    else:
        assert value == Rejection(code)


@pytest.mark.parametrize("operation", ["unbind", "clear", "without_grant"])
def test_gate_has_no_capability_after_release(operation):
    gate = gate_for(expires_at="1970-01-01T00:00:01Z")
    if operation in {"unbind", "clear"}:
        getattr(gate, operation)()
    elif operation == "without_grant":
        gate.bind("native-1", None, input_operation_id="input-1")
    assert gate.admit(notification(), now=1) == Rejection("capability_denied")


def test_gate_budget_and_concurrency_include_current_calls_and_ignore_old_settle():
    gate = gate_for(max_calls=3)
    first, second = [gate.admit(notification(), now=0) for _ in range(2)]
    assert gate.admit(notification(), now=0) == Rejection("tool_busy")
    gate.settle(first.request_id)
    third = gate.admit(notification(), now=0)
    assert isinstance(third, Admission)
    gate.settle(second.request_id)
    assert isinstance(gate.admit(notification(), now=0), Admission)
    gate.bind("native-1", grant(), input_operation_id="input-1")
    current = [gate.admit(notification(), now=0) for _ in range(2)]
    gate.settle(third.request_id)
    assert all(isinstance(value, Admission) for value in current)
    assert gate.admit(notification(), now=0) == Rejection("tool_busy")


class CallbackResponse(io.BytesIO):
    def __init__(self, value, status=200, *, raw=None, content_type="application/json"):
        super().__init__(canonical_json(value) if raw is None else raw)
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = content_type


class CallbackOpener:
    def __init__(self, response):
        self.response, self.calls = response, []

    def open(self, outbound, *, timeout):
        self.calls.append((outbound, timeout))
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


def callback_for(response):
    key = Ed25519PrivateKey.generate()
    opener = CallbackOpener(response)
    callback = GatewayToolCallback("https://gateway.test:8443", "callback", key, ca_file="fixture-ca",
        clock=lambda: 100, nonce=lambda: "A" * 32, opener=opener)
    return callback, opener, key


def test_callback_signs_exact_path_body_and_transport_epoch_without_user_credentials():
    admission = gate_for().admit(notification(), now=0)
    result = {"status": "fetched", "request_id": admission.request_id, "tool_call_id": "call_1",
              "fact": fact(), "budget": {"calls_remaining": 7, "result_bytes_remaining": 1000}}
    callback, opener, key = callback_for(CallbackResponse(result))
    assert callback.call(admission, runtime_epoch="runtime-1") == result
    outbound, timeout = opener.calls[0]
    assert outbound.full_url == "https://gateway.test:8443/internal/v1/dsh-tools/calls" and timeout == 25
    verifier = RequestVerifier({"callback": key.public_key()}, permitted_roles={"dsh_tool_callback"},
        roles={"callback": "dsh_tool_callback"}, clock=lambda: 100)
    headers = Message()
    for name, value in outbound.header_items():
        headers[name] = value
    from aiops.security.request_signature import SignatureError
    tampered = {**admission.call, "input_operation_id": "other-parent-input"}
    with pytest.raises(SignatureError) as denied:
        verifier.verify("POST", "/internal/v1/dsh-tools/calls", headers, canonical_json(tampered),
                        runtime_epoch="runtime-1")
    assert denied.value.code == "unauthorized"
    assert verifier.verify("POST", "/internal/v1/dsh-tools/calls", headers, outbound.data,
                           runtime_epoch="runtime-1") == "dsh_tool_callback"
    assert json.loads(outbound.data) == admission.call
    assert not any(name.lower() in {"authorization", "cookie"} for name in headers)


@pytest.mark.parametrize("kind", ["network", "redirect", "oversized", "association", "status", "duplicate", "content_type"])
def test_callback_rejects_unsafe_responses_without_retry(kind):
    admission = gate_for().admit(notification(), now=0)
    value = {"status": "pending", "request_id": admission.request_id, "tool_call_id": "call_1",
             "command_ref": "command-1", "budget": {"calls_remaining": 7, "result_bytes_remaining": 1000}}
    if kind == "network":
        response = error.URLError("private details")
    elif kind == "redirect":
        response = error.HTTPError("https://gateway.test", 302, "redirect", Message(), io.BytesIO(b""))
    elif kind == "oversized":
        response = CallbackResponse(value, 202, raw=b" " * 65537)
    elif kind == "association":
        response = CallbackResponse({**value, "request_id": "f" * 32}, 202)
    elif kind == "status":
        response = CallbackResponse(value, 200)
    elif kind == "duplicate":
        response = CallbackResponse(value, 202, raw=b'{"status":"pending","status":"pending"}')
    else:
        response = CallbackResponse(value, 202, content_type="text/plain")
    callback, opener, _ = callback_for(response)
    with pytest.raises(ToolCallbackError) as denied:
        callback.call(admission, runtime_epoch="runtime-1")
    assert denied.value.code == "connector_read_failed" and len(opener.calls) == 1
    assert "private details" not in str(denied.value)


@pytest.mark.parametrize("code,status", [("principal_revoked", 403), ("stale_epoch", 409), ("audit_unavailable", 503)])
def test_callback_preserves_known_error_codes_with_fixed_text(code, status):
    admission = gate_for().admit(notification(), now=0)
    callback, opener, _ = callback_for(CallbackResponse({"error": {"code": code, "message": "private details"}}, status))
    with pytest.raises(ToolCallbackError) as denied:
        callback.call(admission, runtime_epoch="runtime-1")
    assert denied.value.code == code and "private details" not in str(denied.value)
    assert len(opener.calls) == 1


@pytest.mark.parametrize("url", ["http://gateway.test", "https://user:pass@gateway.test", "https://gateway.test/path",
                                "https://gateway.test?query=1", "https://gateway.test/#fragment"])
def test_callback_requires_pinned_https_origin(url):
    with pytest.raises(ValueError):
        GatewayToolCallback(url, "callback", Ed25519PrivateKey.generate(), ca_file="fixture-ca",
            clock=lambda: 0, nonce=lambda: "A" * 32, opener=CallbackOpener(None))


def test_native_tool_facts_and_persona_use_real_rc2_results(native_tools, caplog):
    from tool_access_fixtures import query_count, rows
    f = native_tools
    first_grant = f.issue()
    first_receipt = f.submit(tool_grant=first_grant)
    assert f.service.drain(20)
    first = f.service.view('native-1')
    assert first['execution'] == 'completed' and first['result']['text'] == 'NATIVE_TOOL_OK'
    first_fact = rows(f.gateway, 'tool_calls')[0]['fact_id']
    assert first['result']['fact_refs'] == [first_fact]
    second_grant = f.issue()
    second_receipt = f.submit(action='continue', tool_grant=second_grant)
    assert f.service.drain(20)
    calls = rows(f.gateway, 'tool_calls')
    assert query_count(f.gateway) == 2 and all(call['state'] == 'fetched' for call in calls)
    assert [call['tool_call_id'] for call in calls] == ['call_1', 'call_1']
    page = f.runtime.query('native-1', kind='history', limit=100)
    refs = [event['display']['fact_refs'] for event in page['events'] if event['type'] == 'answer']
    assert refs == [[call['fact_id']] for call in calls]
    assert f.service.view('native-1')['result']['fact_refs'] == refs[-1]
    prompt = json.dumps(f.model.calls[0]['messages'])
    assert 'Use supplied context and authorized read-only tools.' in prompt
    assert 'Additional system data requires explicit user confirmation in AIOps.' not in prompt
    native = ''.join(path.read_text() for path in (f.root / 'home' / 'sessions').rglob('*.jsonl'))
    events = [json.loads(line) for line in native.splitlines() if line.strip()]
    by_seq = {event.get('seq'): event for event in events}
    for event in events:
        if event['type'] == 'tool/result':
            assert by_seq[event['sourceEventSeqs'][0]]['type'] == 'tool/call'
    assert list((f.root / 'responses').iterdir()) == []
    public = json.dumps([first_receipt, second_receipt, first, f.service.view('native-1'), page])
    for issued in (first_grant, second_grant):
        assert issued['capability'] not in native + json.dumps(f.model.calls) + public + caplog.text


def test_native_late_requests_follow_held_session_and_epoch(native_tools):
    from tool_access_fixtures import query_count, rows
    from apps.aiops_k8s_gateway.tool_access import ToolAccessError
    f = native_tools
    old = f.issue()
    f.submit(tool_grant=old)
    assert f.service.drain(20)
    assert f.replay() == {'error': 'capability_denied'}
    assert query_count(f.gateway) == 1
    f.model.hold = True
    f.submit('native-2', tool_grant=f.issue('native-2'))
    assert f.model.entered.wait(5)
    try:
        assert f.replay() == {'error': 'capability_denied'}
        assert query_count(f.gateway) == 1
    finally:
        f.model.release.set()
    assert f.service.drain(20)
    f.model.entered.clear()
    f.model.release.clear()
    latest = f.issue()
    f.submit(action='continue', tool_grant=latest)
    assert f.model.entered.wait(5)
    try:
        late = f.replay()
        assert late['aiops_tool_result_v1'] is True
        call = rows(f.gateway, 'tool_calls')[-1]
        current_grant = next(item for item in rows(f.gateway, 'tool_grants') if item['id'] == call['tool_grant_id'])
        current_session = next(item for item in rows(f.gateway, 'tool_sessions') if item['id'] == current_grant['tool_session_id'])
        assert current_session['native_id'] == 'native-1' and call['tool_call_id'] == 'call_1'
        assert query_count(f.gateway) == 3
    finally:
        f.model.release.set()
    assert f.service.drain(20)
    # A late notification has no native tool/result receipt and cannot be cited.
    assert late['fact_id'] not in f.service.view('native-1')['result']['fact_refs']
    with f.service.management_guard():
        assert f.replay() == {'error': 'capability_denied'}
        before = query_count(f.gateway)
        f.service.activate(f.revision)
    with pytest.raises(ToolAccessError) as stale:
        f.gateway.core.invoke(f.gateway.call(capability=latest['capability']), transport_key_id='s1-callback',
            transport_epoch=f.service.runtime_epoch, http_request_id='after-activate')
    assert stale.value.code == 'stale_epoch' and query_count(f.gateway) == before
    f.model.hold = False
    baseline = len(f.model.calls)
    f.submit(action='continue')
    assert f.service.drain(20)
    assert all('k8s_deployment_status' not in [tool['function']['name'] for tool in request.get('tools', [])]
               for request in f.model.calls[baseline:])
    assert f.replay() == {'error': 'capability_denied'}
    assert query_count(f.gateway) == before


def test_native_probe_child_has_no_business_proxy_or_capability(native_tools):
    from concurrent.futures import ThreadPoolExecutor
    from tool_access_fixtures import query_count
    f = native_tools
    f.submit(tool_grant=f.issue())
    assert f.service.drain(20)
    baseline = len(f.model.calls)
    f.model.hold = True
    with f.service.management_guard(), ThreadPoolExecutor(max_workers=1) as executor:
        probe = executor.submit(f.runtime.probe, f.revision, f.model.nonce)
        try:
            assert f.model.entered.wait(10)
            assert f.replay() == {'error': 'capability_denied'}
        finally:
            f.model.release.set()
        assert probe.result(timeout=20).ok
    assert query_count(f.gateway) == 1 and f.proxy.state == 'alive'
    assert len(f.model.calls) == baseline + 2
    for request in f.model.calls[baseline:]:
        assert [tool['function']['name'] for tool in request['tools']] == ['readiness_probe']


def test_native_netdev_real_grant_registration_scope_skill_and_swap(native_netdevice):
    f = native_netdevice
    gateway = f.gateway
    from tool_access_fixtures import issuing_input
    generation = f.proxy.bind("bound", gateway.grant, input_operation_id=issuing_input(gateway, gateway.grant))
    f.proxy.confirm(generation)
    bound = f.command("create")
    f.proxy.confirm(generation)
    tool_names = lambda view: {tool["name"] for tool in view["tools"]}
    assert {"netdev_interfaces", "netdev_bounce_receipt"} <= tool_names(bound)
    assert "netdev_bounce_interface" not in tool_names(bound)
    assert not {tool["name"] for tool in bound["globalTools"]} & {"netdev_interfaces", "netdev_bounce_receipt"}
    definition = next(tool for tool in bound["tools"] if tool["name"] == "netdev_interfaces")
    source = next(tool for tool in gateway.grant["tools"] if tool["name"] == "netdev_interfaces")
    assert definition["parameters"] == source["input_schema"] and definition["description"] == source["description"]
    skill = gateway.grant["skills"][0]
    assert [item["name"] for item in bound["skills"]] == [skill["name"]]
    assert bound["bodies"][0]["content"] == skill["content"]
    unrelated = f.command("create", "unrelated")
    child = f.command("create", "child", parent_id="bound")
    assert "netdev_interfaces" not in tool_names(unrelated)
    assert "netdev_interfaces" in tool_names(child)
    assert unrelated["skills"] == child["skills"] == []
    assert f.command("load", "child", name=skill["name"])["skill"] is None
    for agent in ("unrelated", "child"):
        assert f.command("execute", agent, name="netdev_interfaces")["isError"]
    assert f.command("forged", name="netdev_interfaces") == {"error": "capability_denied"}
    assert gateway.provider.calls == []
    loaded = f.command("execute", name="skill", args={"name": skill["name"]})
    assert not loaded["isError"] and loaded["value"]["content"] == skill["content"]
    result = f.command("execute", name="netdev_interfaces", args={"interface": "eth0"})
    assert not result["isError"] and result["value"]["aiops_tool_result_v1"]
    assert len(gateway.provider.calls) == 1
    # Re-issue through Gateway, do not manufacture a replacement catalog.
    gateway.grant = gateway.issue(("netdev_bounce_receipt@1",))
    f.proxy.confirm(f.proxy.bind("bound", gateway.grant, input_operation_id=issuing_input(gateway, gateway.grant)))
    view = f.command("inspect")
    assert "netdev_interfaces" not in tool_names(view) and "netdev_bounce_receipt" in tool_names(view)
    assert view["skills"] == []
    assert f.command("execute", name="netdev_interfaces")["isError"]
    assert len(gateway.provider.calls) == 1
    evidence = f.command("evidence")
    assert evidence["externalRequests"] == evidence["scriptedRequests"] == 0
    assert not [event for event in evidence["events"] if event["type"] in {"tool/call", "tool/result"}]
    # Direct tools.execute is real, but rc2 records durable tool lifecycle in
    # its model-step loop. This test claims dispatch/scope only, never history.


def test_native_netdev_fact_refs_require_real_native_history(native_netdevice, record_property):
    f = native_netdevice
    gateway = f.gateway
    from tool_access_fixtures import issuing_input
    f.proxy.confirm(f.proxy.bind("bound", gateway.grant, input_operation_id=issuing_input(gateway, gateway.grant)))
    f.command("create")
    assert f.command("turn") == {"status": "idle", "remaining": 0}
    assert len(gateway.provider.calls) == 1
    evidence = f.command("evidence")
    assert evidence["externalRequests"] == 0 and evidence["scriptedRequests"] == 2
    calls = [event for event in evidence["events"] if event["type"] == "tool/call"]
    results = [event for event in evidence["events"] if event["type"] == "tool/result"]
    assert len(calls) == len(results) == 1
    assert calls[0]["data"]["name"] == "netdev_interfaces"
    assert results[0]["sourceEventSeqs"] == [calls[0]["seq"]]
    message = results[0]["data"]["message"]
    assert message["isError"] is False
    assert message["source"]["callId"] == calls[0]["data"]["callId"]
    native_result = json.loads(message["content"][0]["text"])
    assert native_result["aiops_tool_result_v1"] is True
    page = f.runtime.query("bound", kind="history", limit=100)
    candidates = [ref for event in page["events"] for ref in event["display"].get("fact_refs", [])]
    assert candidates == [native_result["fact_id"]]
    assert native_result["fact"]["fact_id"] == candidates[0]
    with gateway.state.database.connect() as conn:
        verified = gateway.core.verified_fact_refs_in(conn, candidates=candidates, context=gateway.context, principal=gateway.principal, input_operation_id=issuing_input(gateway, gateway.grant))
        assert gateway.core.verified_fact_refs_in(conn, candidates=candidates, context=replace(gateway.context, context_id="foreign-chat"), principal=gateway.principal, input_operation_id=issuing_input(gateway, gateway.grant)) == set()
        accepted = gateway.core.accepted_facts_in(conn, context=gateway.context, fact_ids=verified, principal=gateway.principal, input_operation_id=issuing_input(gateway, gateway.grant))
    assert verified == set(candidates)
    assert accepted == [{"tool_revision": "netdev_interfaces@1", "fact": native_result["fact"], "display": gateway.spec["tools"][0]["display"]}]
    record_property("g28_native_history", json.dumps({"call_seq": calls[0]["seq"],
        "result_seq": results[0]["seq"], "candidate_count": len(candidates),
        "verified_count": len(verified), "scripted_requests": evidence["scriptedRequests"],
        "external_requests": evidence["externalRequests"]}))
