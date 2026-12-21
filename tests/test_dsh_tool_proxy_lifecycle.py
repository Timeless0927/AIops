"""SDK bridge concurrency, lifecycle and the actual platform plugin on Node."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import queue
import subprocess
import threading
from types import SimpleNamespace

import pytest

from apps.aiops_dsh_runtime.tool_gate import ToolCallGate
from apps.aiops_dsh_runtime.tool_proxy import ToolProxy, TOOL_NOTIFICATION
from apps.aiops_dsh_runtime.service import RuntimeService, RuntimeErrorResponse
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig
from aiops.contracts.dsh_model_provider import ProviderRevision
from test_dsh_runtime_tool_proxy import grant, notification
from test_dsh_runtime_service import Adapter, DIGEST, input_for
from dsh_tool_contract_fixtures import tool_fact as fact
from test_dsh_input_delivery import admission_case

NODE = "node"


class Subscription:
    def __init__(self, predicate):
        self.predicate, self.frames = predicate, queue.Queue()
        self.closed = False
        self.drained = threading.Event()

    def drain(self, receive):
        while True:
            try:
                item = self.frames.get_nowait()
            except queue.Empty:
                self.drained.set()
                return
            if isinstance(item, BaseException):
                raise item
            if self.predicate(item):
                receive(item)

    def close(self):
        self.closed = True


class Client:
    def subscribe_notifications(self, predicate):
        self.subscription = Subscription(predicate)
        return self.subscription

    def send(self, value, method=TOOL_NOTIFICATION):
        self.subscription.frames.put(SimpleNamespace(method=method, payload=value))


class Callback:
    def __init__(self):
        self.calls = queue.Queue()
        self.release = threading.Event()

    def call(self, admission, *, runtime_epoch):
        self.calls.put((admission, runtime_epoch))
        assert self.release.wait(3)
        return {"status": "fetched", "fact": fact()}


def bridge(tmp_path, *, stop_timeout=1):
    counter = iter(range(1000))
    callback = Callback()
    proxy = ToolProxy(ToolCallGate(request_id_factory=lambda: f"{next(counter):032x}"), callback,
        response_dir=tmp_path / "responses", runtime_epoch=lambda: "epoch-1", clock=lambda: 0,
        stop_timeout=stop_timeout)
    proxy.patch()
    client = Client()
    proxy.attach(client)
    proxy.bind("native-1", grant(), input_operation_id="input-1")
    return proxy, client, callback


def test_detach_stops_consumer_before_new_attach(tmp_path):
    proxy, client, callback = bridge(tmp_path)
    client.send(notification())
    assert callback.calls.get(timeout=1)[1] == "epoch-1"
    with ThreadPoolExecutor(max_workers=1) as executor:
        stopped = executor.submit(proxy.detach)
        callback.release.set()
        stopped.result(timeout=2)
    assert client.subscription.closed and list((tmp_path / "responses").iterdir()) == []
    new = Client()
    proxy.attach(new)
    proxy.bind("native-2", grant(), input_operation_id="input-2")
    client.send(notification())
    assert new.subscription.drained.wait(1)
    assert callback.calls.empty()
    proxy.detach()


def test_proxy_detach_timeout_refuses_attach_until_old_worker_exits(tmp_path):
    proxy, client, callback = bridge(tmp_path, stop_timeout=0.01)
    client.send(notification())
    callback.calls.get(timeout=1)
    try:
        with pytest.raises(RuntimeError, match="within its bound"):
            proxy.detach()
        with pytest.raises(RuntimeError, match="not stopped"):
            proxy.attach(Client())
    finally:
        callback.release.set()
        proxy.detach()


@pytest.mark.parametrize("operation", ["close", "deactivate"])
def test_detach_timeout_still_closes_sdk_and_transport(tmp_path, caplog, operation):
    client, callback, proxies = Client(), Callback(), []
    def factory(identity):
        proxy = ToolProxy(ToolCallGate(request_id_factory=lambda: "1" * 32), callback,
            response_dir=tmp_path / identity["child_generation"] / "responses",
            runtime_epoch=lambda: identity["runtime_epoch"], stop_timeout=.01)
        proxies.append(proxy)
        return proxy
    closed = []
    class Sdk:
        alive = True
        def __init__(self, _config): self.client = client
        def start(self): pass
        def close(self): closed.append("sdk")
    class Transport:
        base_url, marker = "http://127.0.0.1:1/v1", "synthetic"
        def __init__(self, *args, **kwargs): pass
        def start(self): pass
        def close(self): closed.append("transport")
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=tmp_path / "home", workspace=tmp_path),
        SimpleNamespace(require_allowed=lambda *args: None), sdk_factory=Sdk, transport_factory=Transport, tool_proxy_factory=factory)
    runtime.activate(ProviderRevision("revision", "http://fixture.svc/v1", "cluster_internal", "model", 10, "synthetic"))
    runtime.prepare_input({"native_id": "native-1", "operation_id": "input-1", "runtime_epoch": "epoch",
        "child_generation": "child", "capacity_class": "interactive", "model_revision": "revision",
        "profile_digest": "a" * 64, "request_digest": "b" * 64})
    proxy = proxies[0]
    proxy.bind("native-1", grant(), input_operation_id="input-1")
    client.send(notification())
    callback.calls.get(timeout=1)
    try:
        with pytest.raises(RuntimeError, match="within its bound" if operation == "close" else "Input executions"):
            getattr(runtime, operation)()
        if operation == "deactivate":
            with pytest.raises(RuntimeError, match="within its bound"):
                runtime.close()
        assert "sdk" in closed and "transport" in closed and not runtime.alive
        with pytest.raises(RuntimeError, match="not stopped"):
            proxy.attach(Client())
        assert sum("Tool consumer stop timed out" in record.message for record in caplog.records) == 1
    finally:
        callback.release.set()
        proxy.detach()
        runtime.close()


def test_gate_bind_unbind_is_serialized_and_old_worker_cannot_change_new_binding(tmp_path):
    proxy, client, callback = bridge(tmp_path)
    client.send(notification())
    first, _ = callback.calls.get(timeout=1)
    proxy.unbind()
    proxy.bind("native-2", grant(), input_operation_id="input-2")
    client.send(notification(requestId="2" * 32, sessionId="native-2"))
    second, _ = callback.calls.get(timeout=1)
    assert first.call["native_id"] == "native-1" and second.call["native_id"] == "native-2"
    with proxy._worker_lock:
        workers = tuple(proxy._workers)  # Join only to observe both completed writes.
    callback.release.set()
    try:
        for worker in workers:
            worker.join(1)
            assert not worker.is_alive()
        directory = tmp_path / "responses"
        assert not (directory / ("response-" + "1" * 32 + ".json")).exists()
        assert json.loads((directory / ("response-" + "2" * 32 + ".json")).read_text())["fact_id"] == fact()["fact_id"]
    finally:
        proxy.detach()


def test_proxy_sdk_failure_clears_gate_without_blocking_subscription_next(tmp_path):
    proxy, client, callback = bridge(tmp_path)
    client.subscription.frames.put(RuntimeError("child lost"))
    proxy.detach()
    assert callback.calls.empty() and client.subscription.closed


class RecordingProxy:
    state = "alive"
    def __init__(self):
        self.events = []
    def bind(self, *args, input_operation_id): self.events.append(("bind", *args, input_operation_id))
    def confirm(self, generation): pass
    def unbind(self): self.events.append(("unbind",))
    def clear(self): self.events.append(("clear",))


@pytest.mark.parametrize("error", [OSError("disk unavailable"), FileExistsError("duplicate frame")])
def test_proxy_response_write_failure_only_drops_one_frame(tmp_path, monkeypatch, error):
    import os
    proxy, client, callback = bridge(tmp_path)
    failed = threading.Event()
    original = os.open
    def open_file(path, *args, **kwargs):
        if not failed.is_set() and str(path).endswith(".tmp"):
            failed.set()
            raise error
        return original(path, *args, **kwargs)
    monkeypatch.setattr(os, "open", open_file)
    try:
        client.send(notification(sessionId="other-session"))
        assert failed.wait(1)
        client.send(notification(requestId="2" * 32))
        assert callback.calls.get(timeout=1)[0].call["native_id"] == "native-1"
        assert proxy.state == "alive" and proxy.metrics()["response_write_errors"] == 1
    finally:
        callback.release.set()
        proxy.detach()


def test_proxy_consumer_exit_is_observable_without_changing_model_ready(tmp_path, caplog):
    proxy, client, callback = bridge(tmp_path)
    adapter = Adapter()
    adapter.tool_proxy = proxy
    service = RuntimeService(adapter, verify_profile=lambda: DIGEST)
    try:
        assert service.health()["tool_proxy"] == "alive"
        client.subscription.frames.put(RuntimeError("child lost sensitive detail"))
        proxy._thread.join(1)
        assert service.health()["tool_proxy"] == "stopped" and service.health()["ready"] is True
        assert proxy.metrics()["consumer_exits"] == 1
        assert "Tool consumer stopped after subscription failure" in caplog.text
        assert "sensitive detail" not in caplog.text
        assert RuntimeService(Adapter(), verify_profile=lambda: DIGEST).health()["tool_proxy"] == "disabled"
    finally:
        proxy.detach()


def test_proxy_service_binds_before_dispatch_and_unbinds_before_slot_release(tmp_path):
    proxy = RecordingProxy()
    class Native(Adapter):
        def dispatch(self, *args, **kwargs):
            assert proxy.events[-1] == ("bind", "native-1", grant(), "operation-1")
            super().dispatch(*args, **kwargs)
    adapter = Native()
    adapter.tool_proxy = proxy
    service = admission_case(tmp_path, adapter=adapter)[0]
    try:
        service.submit("native-1", input_for(service), tool_grant=grant())
        adapter.released.set()
        assert service.drain(1) and proxy.events[-1] == ("unbind",)
        with service.management_guard():
            assert proxy.events[-1] == ("unbind",)
    finally:
        service.close()


@pytest.mark.parametrize("change", ["shutdown", "lost", "epoch"])
def test_service_rechecks_lifecycle_after_preflight_before_binding(change, tmp_path):
    entered, release = threading.Event(), threading.Event()
    proxy = RecordingProxy()
    class PausedAdapter(Adapter):
        def query(self, native_id, **kwargs):
            if kwargs.get("kind") == "preflight":
                entered.set()
                assert release.wait(2)
            return super().query(native_id, **kwargs)
        def activate(self, revision): pass
    adapter = PausedAdapter()
    adapter.tool_proxy = proxy
    service = admission_case(tmp_path, adapter=adapter)[0]
    value = input_for(service)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            submitted = executor.submit(service.submit, "native-1", value, tool_grant=grant())
            try:
                assert entered.wait(1)
                if change == "shutdown":
                    service.begin_shutdown()
                elif change == "lost":
                    adapter.alive = False
                    assert service.health()["ready"] is False
                    adapter.alive = True
                else:
                    with pytest.raises(RuntimeErrorResponse) as blocked:
                        service.activate("new-revision")
                    assert blocked.value.code == "runtime_busy"
                    service.runtime_epoch = "new-epoch"
            finally:
                release.set()
            with pytest.raises(RuntimeErrorResponse) as rejected:
                submitted.result(timeout=2)
        assert rejected.value.code == "runtime_unavailable"
        if change == "epoch":
            assert rejected.value.admission['runtime_epoch'] == value['runtime_epoch']
            assert rejected.value.admission['dispatch_state'] == 'not_dispatched'
        assert not adapter.dispatched and not any(event[0] == "bind" for event in proxy.events)
        assert service.drain(0.1) is True
    finally:
        service.close()


def test_uncertain_recovery_preserves_session_binding(tmp_path):
    proxy, adapter = RecordingProxy(), Adapter()
    adapter.fail_dispatch = True
    adapter.tool_proxy = proxy
    service = admission_case(tmp_path, adapter=adapter)[0]
    with pytest.raises(RuntimeErrorResponse):
        service.submit("native-1", input_for(service), tool_grant=grant())
    assert proxy.events[-1] == ("unbind",)
    adapter.execution, adapter.seq = "completed", 10
    adapter.projection = {**adapter.projection, "input_operation_id": "operation-1", "input_seq": 1, "turn_start_seq": 2, "turn_end_seq": 10}
    service.view("native-1")
    assert not service.drain(.01) and proxy.events[-1] == ("unbind",)
    service.close()


def test_management_and_probe_have_no_tool_binding(tmp_path):
    configs, events = [], []
    class Proxy:
        def patch(self): return tmp_path / "business-tool.patch.yml"
        def attach(self, client): events.append("attach")
        def detach(self): events.append("detach")
    class Sdk:
        alive, client = True, object()
        def __init__(self, config): configs.append(config)
        def start(self): pass
        def close(self): pass
        def submit(self, *args): raise ValueError("controlled probe failure")
    class Transport:
        base_url, marker = "http://127.0.0.1:1/v1", "synthetic"
        def __init__(self, *args, **kwargs): pass
        def start(self): pass
        def close(self): pass
        def wait_for_results(self, **kwargs): return True
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=tmp_path/"home", workspace=tmp_path),
        SimpleNamespace(require_allowed=lambda *args: None), sdk_factory=Sdk,
        transport_factory=Transport, tool_proxy_factory=lambda identity: Proxy())
    revision = ProviderRevision("revision-1", "http://fixture.svc/v1", "cluster_internal", "model", 10, "synthetic")
    try:
        runtime.start()
        runtime.activate(revision)
        before = list(events)
        runtime.probe(revision, "probe-nonce")
        assert events == before
        assert all(path.name != "business-tool.patch.yml" for config in configs for path in config.extra_patches)
        assert all(path.name != "business-tool.patch.yml" for path in configs[-1].extra_patches)
    finally:
        runtime.close()


def test_proxy_actual_plugin_uses_host_identity_once_and_deletes_response(tmp_path):
    plugin = Path(__file__).parents[1] / "apps/aiops_dsh_runtime/tool_proxy.js"
    script = """
import {pathToFileURL} from 'node:url'; import {readFileSync, writeFileSync, existsSync} from 'node:fs';
const {context} = await import(pathToFileURL(process.argv[3])); const host = context('host-session');
const source = readFileSync(process.argv[1], 'utf8');
const {apply} = await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));
let frame; const original = process.stdout.write.bind(process.stdout);
process.stdout.write = raw => { const value = JSON.parse(raw); if (!value.params.requestId) return true;
 frame=value; const id = frame.params.requestId;
 writeFileSync(process.argv[2] + '/response-' + id + '.json', JSON.stringify({aiops_tool_result_v1:true,
 fact_id:'fact-1',fact:{fact_id:'fact-1'}}), {mode:0o600}); return true; };
const bindingPath=process.argv[2]+'/binding.json';
writeFileSync(bindingPath, JSON.stringify({generation:1,native_id:host.agent.id,tools:[{name:'k8s_deployment_status',version:1,description:'Status',input_schema:{type:'object',properties:{},additionalProperties:false}}],skills:[]}),{mode:0o600});
apply(host.ctx, {responseDir:process.argv[2],bindingPath});
await host.emit('agent/created',{agent:host.agent});
const definition=host.tools.get('k8s_deployment_status'),service=host.services.get('aiopsToolProxy');
const exec = {agent:host.agent,name:'k8s_deployment_status',callId:'host-call',signal:new AbortController().signal,parent:{}};
if ((await host.before(exec)).kind!=='allow') throw new Error('parent token denied');
const value = await definition.execute({},exec); let duplicate=false;
try {await service.call(exec,'k8s_deployment_status',{})} catch {duplicate=true}
host.dispose();
original(JSON.stringify({frame,value,duplicate,deleted:!existsSync(process.argv[2]+'/response-'+frame.params.requestId+'.json'),
 hasTimeout:Object.hasOwn(definition,'timeoutMs'), safe:definition.isConcurrencySafe()}));
"""
    result = subprocess.run([NODE, "--input-type=module", "-e", script, str(plugin), str(tmp_path),
        str(Path(__file__).with_name('fixtures') / 'dsh_tool_context.mjs')],
        capture_output=True, text=True, timeout=5, check=True)
    value = json.loads(result.stdout)
    assert value["frame"]["params"]["sessionId"] == "host-session"
    assert value["frame"]["params"]["callId"] == "host-call"
    assert value["duplicate"] and value["deleted"] and value["safe"] and value["hasTimeout"] is False
    assert value['frame']['params']['hasParent'] is True
    assert value["value"]["fact_id"] == "fact-1"


def test_proxy_plugin_and_parent_bridge_return_real_fact_package(tmp_path):
    proxy, client, callback = bridge(tmp_path)
    plugin = Path(__file__).parents[1] / "apps/aiops_dsh_runtime/tool_proxy.js"
    script = """
import {readFileSync} from 'node:fs'; import {pathToFileURL} from 'node:url';
const {context} = await import(pathToFileURL(process.argv[3])); const host=context('native-1');
const {apply}=await import('data:text/javascript;base64,'+Buffer.from(readFileSync(process.argv[1],'utf8')).toString('base64'));
apply(host.ctx,{responseDir:process.argv[2],bindingPath:process.argv[2]+'/../tool-binding.json'});
await host.emit('agent/created',{agent:host.agent});
const tool=host.tools.get('k8s_deployment_status');
const exec={agent:host.agent,name:tool.name,callId:'native-call',signal:new AbortController().signal};
if ((await host.before(exec)).kind!=='allow') throw new Error('denied');
const value=await tool.execute({}, exec);
host.dispose();
console.log(JSON.stringify(value));
"""
    child = subprocess.Popen([NODE, "--input-type=module", "-e", script, str(plugin), str(tmp_path / "responses"),
        str(Path(__file__).with_name('fixtures') / 'dsh_tool_context.mjs')],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        frame = json.loads(child.stdout.readline())
        assert frame['method'] == 'aiops.dsh.tool-proxy.registration'
        client.send(frame['params'], frame['method'])
        frame = json.loads(child.stdout.readline())
        client.send(frame["params"], frame["method"])
        callback.calls.get(timeout=1)
        callback.release.set()
        stdout, stderr = child.communicate(timeout=3)
        assert child.returncode == 0, stderr
        assert json.loads(stdout) == {"aiops_tool_result_v1": True, "fact_id": fact()["fact_id"], "fact": fact()}
        assert list((tmp_path / "responses").iterdir()) == []
    finally:
        callback.release.set()
        child.kill() if child.poll() is None else None
        proxy.detach()
