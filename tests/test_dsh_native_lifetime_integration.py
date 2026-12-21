"""Fixed rc2 native lease/Host integration; local synthetic model only.

Run with the SDK and Runtime versions pinned in requirements-dsh.txt. No
skip/xfail: missing runtime or an unproven lifetime is a failed observation.
"""
import array
import importlib.metadata
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from aiops.contracts.dsh_model_provider import ProviderRevision
from apps.aiops_dsh_runtime.lifecycle_budget import Deadline
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_transport import ModelTransport
from apps.aiops_dsh_runtime.native_lifetime import NativeRoot, NativeRootBusy
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshSdkAdapter

REPO = Path(__file__).resolve().parents[1]


def until(predicate, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(.01)
    raise AssertionError("Native observation deadline expired")


@pytest.fixture
def local_model(tmp_path):
    calls, errors = [], []
    entered, release = threading.Event(), threading.Event()
    release.set()

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            try:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append(body)
                entered.set()
                if not release.wait(20):
                    raise TimeoutError("Synthetic model release deadline")
                answer = "D0_RESUMED" if "D0_CONTINUE" in json.dumps(body) else "D0_INITIAL"
                delta, finish = {"role": "assistant", "content": answer}, "stop"
                if any(t["function"]["name"] == "readiness_probe" for t in body.get("tools", [])):
                    if body["messages"][-1]["role"] == "tool":
                        delta = {"role": "assistant", "content": '{"nonce":"d0-probe-nonce"}'}
                    else:
                        delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": "d0-call",
                            "type": "function", "function": {"name": "readiness_probe",
                            "arguments": '{"nonce":"d0-probe-nonce"}'}}]}
                        finish = "tool_calls"
                chunks = [{"id": "d0-local", "object": "chat.completion.chunk", "created": 1,
                           "model": body["model"], "choices": [{"index": 0, "delta": delta,
                           "finish_reason": reason}]} for delta, reason in ((delta, None), ({}, finish))]
                raw = ("".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
                       + "data: [DONE]\n\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass  # Expected when an explicitly owned orphan is stopped.
            except BaseException as error:  # noqa: BLE001 - preserve model worker failures
                errors.append(repr(error))
            finally:
                self.close_connection = True

    server = ThreadingHTTPServer(("0.0.0.0", 0), Model)
    server.daemon_threads = True
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    identity = {"owner_pid": os.getpid(), "bind": server.server_address,
                "versions": {name: importlib.metadata.version(name) for name in
                             ("deepseek-harness-sdk", "deepseek-harness-runtime-bin")}}
    (tmp_path / "model-identity.json").write_text(json.dumps(identity))
    try:
        yield f"http://127.0.0.1:{port}/v1", calls, entered, release
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(2)
        assert not thread.is_alive()
        # Listener cleanup, independent from TCP TIME_WAIT on prior connections.
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("0.0.0.0", port))
        assert not errors, errors


def config(tmp_path, endpoint):
    from deepseek_harness_runtime import resolve_bundled_launch_args

    return DshRuntimeConfig(dsh_home=tmp_path / "official-home", workspace=tmp_path / "stable-workspace",
        runtime_cwd=tmp_path / "stable-workspace", runtime_dir=tmp_path / "adapter",
        dsh_bin=Path(resolve_bundled_launch_args()[0]), native_openai=True, provider="d0-local", model="d0-model",
        base_url=endpoint, api_key="synthetic-local-marker", request_timeout_seconds=15,
        initialize_timeout_seconds=15, shutdown_timeout_seconds=4,
        extra_patches=(REPO / "apps/aiops_dsh_runtime/readonly.patch.yml",))


def history(adapter, identifier):
    events, after = [], -1
    while True:
        page = adapter.query(identifier, kind="history", limit=100, after_seq=after)
        events.extend(page["events"])
        if not page["has_more"]:
            return events
        after = page["next_seq"]


def test_real_rc2_holds_fd_host_handshake_and_same_cwd_explicit_resume(tmp_path, local_model, monkeypatch):
    endpoint, calls, entered, release = local_model
    base = config(tmp_path, endpoint)
    root = NativeRoot.acquire(base.dsh_home)
    children, adapters, waits = [], [], []
    popen = subprocess.Popen

    def observe(args, *a, **kw):
        child = popen(args, *a, **kw)
        if Path(args[0]).name == "dsh-clean-env":
            children.append(child)
            with (tmp_path / "native-created.jsonl").open("a") as log:
                log.write(json.dumps({"pid": child.pid, "parent": os.getpid(),
                    "wrapper": str(args[0]), "created_ns": time.monotonic_ns()}) + "\n")
        return child

    monkeypatch.setattr(subprocess, "Popen", observe)
    try:
        adapter = DshSdkAdapter(base, lease=root.lease())
        adapters.append(adapter)
        adapter.start()
        assert adapter.alive and root.held(adapter.lease)
        assert len(children) == 1
        record = json.loads(adapter.lease.path.read_text())
        assert record["pid"] == record["pgid"] == children[-1].pid
        release.clear()
        adapter.dispatch("d0-session", "D0_FIRST", action="start")
        assert entered.wait(5)
        assert root.held(adapter.lease)  # Actual store-writer with model in flight.
        release.set()
        adapter.wait("d0-session")
        initial = history(adapter, "d0-session")
        assert adapter.query("d0-session")["result"]["text"] == "D0_INITIAL"
        assert root.held(adapter.lease)  # Runtime still owns writer FD after terminal.
        adapter.close()
        waits.append(children[-1].wait(timeout=3))
        assert waits[-1] == 0 and adapter.lease.retired
        count = len(calls)
        cold = DshSdkAdapter(replace(base, initialize_model=False), lease=root.lease())
        adapters.append(cold)
        cold.start()  # client.start + public Host handshake, zero model initialization.
        assert cold.alive and root.held(cold.lease)
        assert history(cold, "d0-session") == initial and len(calls) == count == 1
        cold.close()
        waits.append(children[-1].wait(timeout=3))
        assert waits[-1] == 0
        resumed = DshSdkAdapter(base, lease=root.lease())
        adapters.append(resumed)
        resumed.start()
        resumed.dispatch("d0-session", "D0_CONTINUE", action="continue")
        resumed.wait("d0-session")
        after = history(resumed, "d0-session")
        assert after[:len(initial)] == initial
        assert resumed.query("d0-session")["result"]["text"] == "D0_RESUMED"
        assert len(calls) == count + 1 == 2
        resumed.close()
        waits.append(children[-1].wait(timeout=3))
        assert waits[-1] == 0
        assert root.close()
        next_owner = NativeRoot.acquire(base.dsh_home)
        assert next_owner.close()
        (tmp_path / "native-result.json").write_text(json.dumps({
            "pids": [p.pid for p in children], "waits": waits, "forced_stop": False,
            "initial_events": len(initial), "resumed_events": len(after),
            "model_requests": len(calls), "cold_model_increment": 0,
            "flush": "unknown", "retired_means": "revoked lease, no holder"}))
    finally:
        release.set()
        failures = []
        for adapter in adapters:
            try:
                adapter.close()
            except BaseException as error:  # noqa: BLE001 - always finish owned cleanup
                failures.append(repr(error))
        # Own Popen objects only. This is final cleanup, never a flush claim.
        forced = []
        for child in children:
            if child.poll() is None:
                child.kill()
                forced.append(child.pid)
            child.wait(timeout=3)
        (tmp_path / "cleanup.json").write_text(json.dumps({"failures": failures, "forced": forced,
            "waits": [p.returncode for p in children], "root_closed": root.close()}))


def test_real_parent_death_orphan_blocks_new_owner_until_lease_converges(tmp_path, local_model):
    endpoint, calls, entered, release = local_model
    release.clear()
    receiver, sender = socket.socketpair()
    # Keep the actual SDK stdin pipe open in this fixture after its parent dies.
    # This deliberately exercises a live orphan, rather than relying on EOF
    # shutdown timing. No fake runtime/FD holder substitutes for the rc2 writer.
    worker = r'''
import array,json,os,socket,subprocess,sys,time
from pathlib import Path
from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
from apps.aiops_dsh_runtime.sdk_adapter import DshSdkAdapter
from tests.test_dsh_native_lifetime_integration import config
directory=Path(sys.argv[1]); channel=socket.socket(fileno=int(sys.argv[3]))
popen=subprocess.Popen
def observe(args,*a,**kw):
    child=popen(args,*a,**kw)
    if Path(args[0]).name=='dsh-clean-env':
        (directory/'native-created.jsonl').write_text(json.dumps({'pid':child.pid,'parent':os.getpid(),'created_ns':time.monotonic_ns()})+'\n')
        channel.sendmsg([str(child.pid).encode()],[(socket.SOL_SOCKET,socket.SCM_RIGHTS,array.array('i',[child.stdin.fileno()]))])
    return child
subprocess.Popen=observe
base=config(directory,sys.argv[2]); root=NativeRoot.acquire(base.dsh_home)
adapter=DshSdkAdapter(base,lease=root.lease()); adapter.start()
(directory/'orphan-identity.json').write_text(json.dumps({'parent':os.getpid(),'lease':str(adapter.lease.path),
    'record':json.loads(adapter.lease.path.read_text())}))
adapter.dispatch('d0-orphan','D0_ORPHAN_INPUT',action='start')
print('dispatched',flush=True)
time.sleep(30)
'''
    stdout = (tmp_path / "parent.stdout").open("w")
    stderr = (tmp_path / "parent.stderr").open("w")
    parent = subprocess.Popen([sys.executable, "-c", worker, str(tmp_path), endpoint, str(sender.fileno())],
        pass_fds=(sender.fileno(),), stdout=stdout, stderr=stderr, start_new_session=True)
    sender.close()
    native_pid, stdin_fd = None, None
    outcome = {"parent_pid": parent.pid, "native_wait": "unknown: orphan is not a direct child",
               "flush": "unknown", "forced_stop": False}
    try:
        receiver.settimeout(20)
        data, ancillary, _, _ = receiver.recvmsg(128, socket.CMSG_SPACE(array.array("i").itemsize))
        native_pid = int(data)
        fds = array.array("i")
        fds.frombytes(ancillary[0][2][:fds.itemsize])
        stdin_fd = fds[0]
        assert entered.wait(15), (tmp_path / "parent.stderr").read_text()
        identity = json.loads((tmp_path / "orphan-identity.json").read_text())
        assert identity["parent"] == parent.pid
        assert identity["record"]["pid"] == identity["record"]["pgid"] == native_pid
        parent.kill()
        outcome["parent_wait"] = parent.wait(timeout=3)
        assert outcome["parent_wait"] == -signal.SIGKILL
        home = config(tmp_path, endpoint).dsh_home
        # Parent owner FD has gone. The only blocking fence is the real native
        # process's inherited child lease, with its model request still in flight.
        with pytest.raises(NativeRootBusy):
            NativeRoot.acquire(home)
        assert len(calls) == 1
        release.set()
        time.sleep(.1)
        with pytest.raises(NativeRootBusy):
            NativeRoot.acquire(home)
        os.close(stdin_fd)
        stdin_fd = None
        # Normal EOF may stop this native; bounded fallback is explicitly forced.
        def acquire_after_exit():
            try:
                return NativeRoot.acquire(home)
            except NativeRootBusy:
                return None
        try:
            replacement = until(acquire_after_exit, 4)
        except AssertionError:
            from apps.aiops_dsh_runtime.native_lifetime import _group_identity
            assert _group_identity(native_pid) == identity["record"]["birth"]
            os.killpg(native_pid, signal.SIGTERM)
            outcome["forced_stop"] = True
            replacement = until(acquire_after_exit, 4)
        assert replacement.close()
        outcome["handoff"] = "lease revoked under same-inode lock; new owner acquired"
    finally:
        release.set()
        if stdin_fd is not None:
            os.close(stdin_fd)
        if parent.poll() is None:
            parent.kill()
        outcome["parent_wait"] = parent.wait(timeout=3)
        outcome["native_pid"] = native_pid
        if native_pid is not None:
            # Only our recorded native token/group, never a guessed residual PGID.
            path = tmp_path / "orphan-identity.json"
            if path.exists():
                from apps.aiops_dsh_runtime.native_lifetime import _group_identity
                record = json.loads(path.read_text())["record"]
                if _group_identity(native_pid) == record["birth"]:
                    os.killpg(native_pid, signal.SIGKILL)
                    outcome["forced_stop"] = True
        receiver.close()
        stdout.close()
        stderr.close()
        (tmp_path / "orphan-result.json").write_text(json.dumps(outcome))


def test_default_factory_wires_history_business_and_isolated_probe(tmp_path, local_model, monkeypatch):
    endpoint, calls, _, _ = local_model
    base = replace(config(tmp_path, endpoint), initialize_model=False)
    root = NativeRoot.acquire(base.dsh_home)
    approved = endpoint.replace("127.0.0.1", "d0-controlled.svc.cluster.local")
    targets = ApprovedModelTargets([{"endpoint": approved, "endpoint_scope": "cluster_internal",
                                    "protocol": "openai-completions"}])
    children, popen = [], subprocess.Popen

    def observe(args, *a, **kw):
        child = popen(args, *a, **kw)
        if Path(args[0]).name == "dsh-clean-env":
            children.append(child)
            with (tmp_path / "native-created.jsonl").open("a") as log:
                log.write(json.dumps({"pid": child.pid, "parent": os.getpid(),
                    "wrapper": str(args[0]), "created_ns": time.monotonic_ns()}) + "\n")
        return child

    monkeypatch.setattr(subprocess, "Popen", observe)
    runtime = NativeModelRuntime(base, targets, native_root=root,
        transport_factory=lambda revision, targets, **kw: ModelTransport(
            revision, targets, resolver=lambda *_: ["127.0.0.1"], **kw))
    revision = ProviderRevision("d0-revision", approved, "cluster_internal", "d0-model", 15, "synthetic-parent-only")
    try:
        runtime.start()
        assert runtime.alive and len(calls) == 0
        runtime.activate(revision)
        runtime.dispatch("d0-default", "D0_FIRST", action="start")
        runtime.wait("d0-default")
        assert runtime.query("d0-default")["result"]["text"] == "D0_INITIAL"
        before = history(runtime, "d0-default")
        assert before
        verification = runtime.probe(revision, "d0-probe-nonce")
        assert verification.ok, verification
        assert len(calls) == 3  # One business request and one tool/answer probe pair.
        assert history(runtime, "d0-default") == before
        assert list((base.resolved_runtime_dir / "probes").iterdir()) == []
        assert runtime.query("d0-default")["result"]["text"] == "D0_INITIAL"
        runtime.close(deadline=Deadline.after(6))
        assert all(p.wait(timeout=3) == 0 for p in children)
        assert len(children) == 3  # history, business, independent probe
        replacement = NativeRoot.acquire(base.dsh_home)
        assert replacement.close()
        (tmp_path / "default-wiring.json").write_text(json.dumps({
            "pids": [p.pid for p in children], "waits": [p.returncode for p in children],
            "probe_ok": verification.ok, "business_unchanged": True, "model_requests": len(calls)}))
    finally:
        try:
            runtime.close(deadline=Deadline.after(6))
        finally:
            forced = []
            for child in children:
                if child.poll() is None:
                    child.kill()
                    forced.append(child.pid)
                child.wait(timeout=3)
            (tmp_path / "default-cleanup.json").write_text(json.dumps({
                "forced": forced, "waits": [p.returncode for p in children], "root_closed": root.close()}))


@pytest.mark.parametrize("close_kind", ["error", "blocked"])
def test_real_sdk_close_failure_still_retires_and_preserves_unfinished_owner(tmp_path, local_model, monkeypatch, close_kind):
    import apps.aiops_dsh_runtime.sdk_adapter as sdk_module
    from apps.aiops_dsh_runtime.native_history import NativeHistoryBridge

    endpoint, _, _, _ = local_model
    base = replace(config(tmp_path, endpoint), initialize_model=False, shutdown_timeout_seconds=.8)
    root = NativeRoot.acquire(base.dsh_home)
    harnesses, children, signals = [], [], []
    factory, popen, killpg = sdk_module._default_harness_factory, subprocess.Popen, os.killpg
    release = threading.Event()
    history_closed = []
    bridge = NativeHistoryBridge(base.resolved_runtime_dir / "native-history", sessions_root=base.dsh_home / "sessions")
    history_close = bridge.close

    def observed_history_close():
        history_closed.append(True)
        return history_close()

    def controlled_factory(**kw):
        harness = factory(**kw)
        original_close = harness.close

        def close():
            if close_kind == "error":
                raise LookupError("injected SDK close failure")
            assert release.wait(5)
            return original_close()

        harness.close = close
        harnesses.append((harness, original_close))
        return harness

    def observe(args, *a, **kw):
        child = popen(args, *a, **kw)
        if Path(args[0]).name == "dsh-clean-env":
            children.append(child)
            with (tmp_path / "native-created.jsonl").open("a") as log:
                log.write(json.dumps({"pid": child.pid, "parent": os.getpid(),
                    "wrapper": str(args[0]), "created_ns": time.monotonic_ns()}) + "\n")
        return child

    def observed_signal(pid, sig):
        signals.append((pid, sig))
        return killpg(pid, sig)

    monkeypatch.setattr(os, "killpg", observed_signal)
    monkeypatch.setattr(sdk_module, "_default_harness_factory", controlled_factory)
    monkeypatch.setattr(subprocess, "Popen", observe)
    bridge.close = observed_history_close
    adapter = DshSdkAdapter(base, lease=root.lease(), history_bridge=bridge)
    try:
        adapter.start()
        before = len(history_closed)
        started = time.monotonic()
        with pytest.raises((LookupError, TimeoutError)):
            adapter.close()
        elapsed = time.monotonic() - started
        assert elapsed < 1.3 and len(history_closed) > before
        assert len(children) == 1 and children[0].wait(timeout=3) in (0, -signal.SIGTERM)
        assert (children[0].pid, signal.SIGTERM) in signals
        if close_kind == "blocked":
            assert not adapter.lease.retired and not root.close()
            with pytest.raises(NativeRootBusy):
                NativeRoot.acquire(base.dsh_home)
        release.set()
        assert adapter.operations.settle(Deadline.after(2))
        for harness, original_close in harnesses:
            harness.close = original_close
        adapter.close()
        assert adapter.lease.retired and root.close()
        (tmp_path / "close-failure-result.json").write_text(json.dumps({
            "kind": close_kind, "elapsed": elapsed, "native_pid": children[0].pid,
            "wait": children[0].returncode, "stop": "retire TERM after SDK close failure",
            "flush": "unknown", "unfinished_close_retained_owner": close_kind == "blocked"}))
    finally:
        release.set()
        for harness, original_close in harnesses:
            harness.close = original_close
        try:
            adapter.close()
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=3)
            root.close()
