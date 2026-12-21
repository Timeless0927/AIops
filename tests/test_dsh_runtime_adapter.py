from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
import json
import os
import subprocess
import sys

import pytest

from apps.aiops_dsh_runtime.native_lifetime import NativeRoot, CONTROL
from apps.aiops_dsh_runtime.sdk_adapter import (
    DshRuntimeConfig,
    DshRuntimeError,
    DshSdkAdapter,
)


@dataclass
class FakeNotification:
    method: str
    payload: dict[str, object]


class FakeSession:
    def __init__(self, session_id: str, calls: list[tuple[str, str]]) -> None:
        self.session_id = session_id
        self.calls = calls

    def run(self, content: str, *, on_notification=None):
        self.calls.append((self.session_id, content))
        notice = FakeNotification("session.event", {"sessionId": self.session_id, "event": {"type": "status"}})
        if on_notification is not None:
            on_notification(notice)
        return SimpleNamespace(
            session_id=self.session_id,
            final_response="native answer",
            finish_reason="completed",
            events=[{"type": "assistant/message", "data": {"text": "native answer"}}],
            notifications=[notice],
        )


class FakeHarness:
    def __init__(self, kwargs: dict[str, object], calls: list[tuple[str, str]]) -> None:
        self.kwargs = kwargs
        self.calls = calls
        self.started = False
        self.resume_calls: list[str] = []
        self.prompt_calls = 0
        self.client = object()

    def start(self) -> None:
        self.started = True

    def close(self) -> None:
        self.started = False

    def start_session(self, session_id: str) -> FakeSession:
        return FakeSession(session_id, self.calls)

    def resume_session(self, session_id: str) -> FakeSession:
        self.resume_calls.append(session_id)
        return FakeSession(session_id, self.calls)


class FakeHistory:
    def __init__(self, root: Path) -> None:
        self.patch = root / "history.patch.yml"
        self.queries: list[str] = []
        self.closed = False

    def prepare(self) -> Path:
        self.patch.parent.mkdir(parents=True, exist_ok=True)
        self.patch.write_text("native history patch")
        return self.patch

    def query(self, client: object, session_id: str, *, timeout_seconds: float):
        self.queries.append(session_id)
        return {"sessionId": session_id, "records": [], "timeout": timeout_seconds}

    def close(self) -> None:
        self.closed = True


def _adapter(tmp_path: Path, *, history: FakeHistory | None = None, holder: list[FakeHarness] | None = None) -> DshSdkAdapter:
    calls: list[tuple[str, str]] = []
    holder = holder if holder is not None else []

    def factory(**kwargs):
        harness = FakeHarness(kwargs, calls)
        holder.append(harness)
        return harness

    config = DshRuntimeConfig(
        dsh_home=tmp_path / "dsh-home",
        workspace=tmp_path,
        runtime_dir=tmp_path / "runtime",
        dsh_bin="/bin/true",
        api_key="model-only-test-key",
    )
    return DshSdkAdapter(
        config,
        history_bridge=history or FakeHistory(tmp_path / "runtime"),
        harness_factory=factory,
        version_provider=lambda _name: "0.2.1rc2",
    )


def test_start_uses_fixed_release_and_does_not_clear_parent_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("AIOPS_TEST_INHERITED_SECRET", "must-stay-in-parent")
    before = dict(__import__("os").environ)
    holder: list[FakeHarness] = []
    adapter = _adapter(tmp_path, holder=holder)

    adapter.start()

    assert dict(__import__("os").environ) == before
    assert holder[0].started is True
    assert adapter.client is holder[0].client
    kwargs = holder[0].kwargs
    assert kwargs["profile"] == "sdk-minimal"
    assert kwargs["model"] == "deepseek-v4-flash"
    assert "AIOPS_TEST_INHERITED_SECRET" not in holder[0].kwargs["env"]
    wrapper = Path(str(kwargs["dsh_bin"]))
    assert wrapper.is_file()

    adapter.close()


def test_actual_child_receives_only_controlled_environment(tmp_path, monkeypatch):
    capture = tmp_path / "capture"
    capture.write_text(f"#!{sys.executable}\nimport os,json\nprint(json.dumps(dict(os.environ)))\n")
    capture.chmod(0o700)
    for name in ("AIOPS_GATEWAY_TOKEN", "KUBECONFIG", "HTTP_PROXY", "NODE_OPTIONS", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "sensitive-parent-value")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "inherited-wrong-model-key")
    holder = []
    native_root = NativeRoot.acquire(tmp_path / "home")
    adapter = DshSdkAdapter(
        DshRuntimeConfig(dsh_home=tmp_path / "home", workspace=tmp_path, dsh_bin=capture,
                         api_key="explicit-model-key", base_url="http://model.invalid"),
        history_bridge=FakeHistory(tmp_path / "history"),
        harness_factory=lambda **kw: holder.append(kw) or FakeHarness(kw, []),
        version_provider=lambda _: "0.2.1rc2", lease=native_root.lease(),
    )
    adapter.start()
    kwargs = holder[0]
    # Simulate the official SDK's inherited environment plus override merge.
    child = json.loads(subprocess.check_output([kwargs["dsh_bin"]], text=True, env={
        **os.environ, **kwargs["env"], "DSH_HOME": str(tmp_path / "home"),
        "DEEPSEEK_API_KEY": kwargs["api_key"], "DEEPSEEK_BASE_URL": kwargs["base_url"],
    }))
    assert not set(child) & {"AIOPS_GATEWAY_TOKEN", "KUBECONFIG", "HTTP_PROXY", "NODE_OPTIONS", "AWS_SECRET_ACCESS_KEY"}
    assert not set(child) & set(CONTROL)
    assert child["DEEPSEEK_API_KEY"] == "explicit-model-key"
    assert child["DEEPSEEK_BASE_URL"] == "http://model.invalid"
    assert child["HOME"].startswith(str(tmp_path))
    assert os.environ["DEEPSEEK_API_KEY"] == "inherited-wrong-model-key"
    adapter.close()
    assert native_root.close()


def test_submit_projects_native_data_and_continue_is_explicit(tmp_path):
    holder: list[FakeHarness] = []
    adapter = _adapter(tmp_path, holder=holder)
    seen: list[dict[str, object]] = []

    first = adapter.submit("native-1", "start", on_notification=seen.append)
    second = adapter.continue_session("native-1", "continue", on_notification=seen.append)

    assert first.session_id == second.session_id == "native-1"
    assert first.finish_reason == "completed"
    assert first.events[0]["type"] == "assistant/message"
    assert seen[0]["method"] == "session.event"
    assert [call[1] for call in holder[0].calls] == ["start", "continue"]
    assert holder[0].resume_calls == []


def test_continue_after_new_adapter_explicitly_resumes_once(tmp_path):
    holder: list[FakeHarness] = []
    adapter = _adapter(tmp_path, holder=holder)

    result = adapter.continue_session("persisted-1", "user clicked continue")

    assert result.session_id == "persisted-1"
    assert holder[0].resume_calls == ["persisted-1"]
    assert [call[1] for call in holder[0].calls] == ["user clicked continue"]


def test_resume_and_history_do_not_prompt_or_retry(tmp_path):
    history = FakeHistory(tmp_path / "runtime")
    holder: list[FakeHarness] = []
    adapter = _adapter(tmp_path, history=history, holder=holder)

    resumed = adapter.resume("persisted-2")
    observed = adapter.history("persisted-2")

    assert resumed.session_id == "persisted-2"
    assert observed["sessionId"] == "persisted-2"
    assert holder[0].calls == []
    assert holder[0].resume_calls == ["persisted-2"]
    assert history.queries == ["persisted-2"]


def test_closed_adapter_never_lazily_spawns_for_late_handler(tmp_path):
    holder = []
    adapter = _adapter(tmp_path, holder=holder)
    adapter.start()
    adapter.close()
    for action in (adapter.start, lambda: adapter.history('late'),
                   lambda: adapter.dispatch('late', 'input', action='start')):
        with pytest.raises(DshRuntimeError) as closed:
            action()
        assert closed.value.code == 'runtime_closed'
    assert len(holder) == 1
    assert holder[0].calls == []


def test_sdk_failure_is_not_retried(tmp_path):
    calls = 0

    class FailingSession(FakeSession):
        def run(self, content: str, *, on_notification=None):
            nonlocal calls
            calls += 1
            raise RuntimeError("transport broke")

    class FailingHarness(FakeHarness):
        def start_session(self, session_id: str):
            return FailingSession(session_id, self.calls)

    def factory(**kwargs):
        return FailingHarness(kwargs, [])

    config = DshRuntimeConfig(dsh_home=tmp_path / "home", workspace=tmp_path, dsh_bin="/bin/true")
    adapter = DshSdkAdapter(
        config,
        history_bridge=FakeHistory(tmp_path / "runtime"),
        harness_factory=factory,
        version_provider=lambda _name: "0.2.1rc2",
    )

    with pytest.raises(RuntimeError, match="transport broke"):
        adapter.submit("native-failure", "one attempt")
    assert calls == 1


def test_release_mismatch_fails_before_start(tmp_path):
    started = False

    def factory(**_kwargs):
        nonlocal started
        started = True
        return FakeHarness({}, [])

    config = DshRuntimeConfig(dsh_home=tmp_path / "home", workspace=tmp_path, dsh_bin="/bin/true")
    adapter = DshSdkAdapter(
        config,
        history_bridge=FakeHistory(tmp_path / "runtime"),
        harness_factory=factory,
        version_provider=lambda _name: "0.2.1rc1",
    )

    with pytest.raises(DshRuntimeError) as error:
        adapter.start()
    assert error.value.code == "runtime_version_mismatch"
    assert started is False


@pytest.mark.parametrize("limits", [{}, {"context_window_tokens": 1048576, "max_output_tokens": 8192}])
def test_native_route_renders_current_revision_window_and_output_limits(tmp_path, limits):
    import yaml
    from aiops.contracts.dsh_model_provider import ProviderRevision
    from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
    from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
    revision = ProviderRevision("revision-window", "https://fixture.invalid/v1", "external", "ops-model", 30,
                                "synthetic-parent-only", **limits)
    base = DshRuntimeConfig(dsh_home=tmp_path / "home", workspace=tmp_path, runtime_dir=tmp_path / "runtime", dsh_bin="/bin/true")
    holder, configs = [], []
    class Transport:
        base_url, marker = "http://127.0.0.1:1/v1", "synthetic-marker"
        def __init__(self, *args, **kwargs): pass
        def start(self): pass
        def close(self): pass
    def sdk(config):
        configs.append(config)
        return DshSdkAdapter(config, history_bridge=FakeHistory(tmp_path / "history"),
            harness_factory=lambda **kw: holder.append(kw) or FakeHarness(kw, []), version_provider=lambda _: "0.2.1rc2")
    runtime = NativeModelRuntime(base, ApprovedModelTargets([{"endpoint": revision.endpoint, "endpoint_scope": "external",
                                                           "protocol": "openai-completions"}]), sdk_factory=sdk, transport_factory=Transport)
    try:
        runtime.activate(revision)
        config = configs[0]
        patch = yaml.safe_load((config.resolved_runtime_dir / "model-route.patch.yml").read_text())
        model = patch[2]["insert"][0]["config"]["providers"]["aiops-managed-openai"]["models"][0]
        assert model["contextWindow"] == limits.get("context_window_tokens", 65536)
        assert model["maxTokens"] == limits.get("max_output_tokens", 4096)
        # initialize keeps the pre-S2 payload shape; route limits remain revision-bound.
        assert holder[0]["max_tokens"] is None
        assert config.request_timeout_seconds == 30
        assert config.api_key == "synthetic-marker" and revision.api_key not in str(holder)
    finally:
        runtime.close()


def test_default_revision_initialize_payload_matches_b78e7e0(tmp_path, monkeypatch):
    from deepseek_harness import DeepSeekHarness
    from deepseek_harness.client import HarnessClient
    from aiops.contracts.dsh_model_provider import ProviderRevision
    from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime

    observed = []
    monkeypatch.setattr(HarnessClient, "start", lambda self: None)
    monkeypatch.setattr(HarnessClient, "request", lambda self, method, payload, **kw: observed.append((method, payload)))
    base = DshRuntimeConfig(dsh_home=tmp_path / "home", workspace=tmp_path, dsh_bin="/bin/true")
    revision = ProviderRevision("revision", "https://fixture.invalid/v1", "external", "ops-model", 30, "fixture-only")
    config = NativeModelRuntime._model_config(base, revision,
                                             SimpleNamespace(base_url="http://127.0.0.1:1/v1", marker="fixture-marker"))
    native_root = NativeRoot.acquire(config.dsh_home)
    # This payload test intercepts SDK start: the public factory seam supplies
    # the official constructor without claiming an actual launcher/Host handshake.
    adapter = DshSdkAdapter(config, history_bridge=FakeHistory(tmp_path / "history"),
                            harness_factory=DeepSeekHarness, lease=native_root.lease(),
                            version_provider=lambda _: "0.2.1rc2")
    try:
        adapter.start()
        # Fixed pre-S2 initialize payload: no maxTokens override.
        assert observed == [("initialize", {
            "cwd": str(tmp_path.resolve()), "provider": "aiops-managed-openai", "model": "ops-model",
        })]
    finally:
        adapter.close()
        assert native_root.close()
