"""No-model rc2 child consuming a real Gateway-issued synthetic grant."""
import importlib.metadata
import json
from pathlib import Path
import secrets
import threading
import time
from types import SimpleNamespace

import pytest

from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshSdkAdapter
from apps.aiops_dsh_runtime.tool_gate import ToolCallGate
from apps.aiops_dsh_runtime.tool_proxy import ToolProxy
from synthetic_netdevice_fixtures import netdevice


@pytest.fixture
def native_netdevice(netdevice, tmp_path):
    pytest.importorskip("deepseek_harness")
    assert importlib.metadata.version("deepseek-harness-sdk") == "0.2.1rc2"
    assert importlib.metadata.version("deepseek-harness-runtime-bin") == "0.2.1rc2"
    assert json.loads(Path("/tmp/dsh-official-rc2/package.json").read_text())["version"] == "0.2.1-rc.2"
    f = netdevice
    control = tmp_path / "control"
    control.mkdir()
    proxy = ToolProxy(ToolCallGate(request_id_factory=lambda: secrets.token_hex(16)), f.callback,
        response_dir=tmp_path / "responses", runtime_epoch=lambda: f.health["runtime_epoch"],
        clock=lambda: f.state.now[0])
    probe = tmp_path / "probe.patch.yml"
    probe.write_text('- insert:\n    - id: g28-netdevice-probe\n      name: ' +
        json.dumps(str(Path("tests/fixtures/synthetic_netdevice/native_probe.js").resolve())) +
        '\n      config:\n        directory: ' + json.dumps(str(control)) + '\n')
    native_root = NativeRoot.acquire(tmp_path / 'home')
    runtime = DshSdkAdapter(DshRuntimeConfig(dsh_home=tmp_path / "home", workspace=tmp_path / "work",
        runtime_dir=tmp_path / "runtime", initialize_model=False,
        extra_patches=(Path("apps/aiops_dsh_runtime/readonly.patch.yml").resolve(), proxy.patch(), probe)), lease=native_root.lease())

    def command(action, agent_id="bound", **changes):
        identifier = secrets.token_hex(16)
        target = control / f"command-{identifier}.json"
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps({"action": action, "agent_id": agent_id, **changes}))
        temporary.replace(target)
        response = control / f"result-{identifier}.json"
        deadline = time.monotonic() + 8
        while not response.exists() and time.monotonic() < deadline:
            threading.Event().wait(.01)
        assert response.exists(), runtime.client._runtime_diagnostics()
        value = json.loads(response.read_text())
        response.unlink()
        return value
    try:
        runtime.start()
        proxy.attach(runtime.client)
        yield SimpleNamespace(gateway=f, proxy=proxy, runtime=runtime, command=command, root=tmp_path)
    finally:
        proxy.detach()
        runtime.close()
        assert native_root.close()
