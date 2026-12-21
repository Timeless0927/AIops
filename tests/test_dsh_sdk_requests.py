"""Explicit SDK input identity/cancel boundaries; controlled external client only."""
from dataclasses import replace
import subprocess

import pytest

from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeError, DshSdkAdapter
from test_dsh_sdk_adapter_lifecycle import Rig


def build(rig):
    class History:
        def prepare(self):
            path = rig.config.resolved_runtime_dir / "test-history.yml"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("[]")
            return path

        def query(self, *args, **kwargs):
            return {"native_id": "A"}

        def close(self):
            pass

    def factory(**options):
        rig.request_options = options
        return rig.factory(**options)

    adapter = DshSdkAdapter(rig.config, harness_factory=factory, history_bridge=History(),
                            version_provider=lambda _: "0.2.1rc2")
    rig.adapters.append(adapter)
    return adapter


@pytest.fixture
def sdk(tmp_path):
    rig = Rig(tmp_path)
    rig.config = replace(rig.config, runtime_epoch="epoch-current")
    adapter = build(rig)
    try:
        yield rig, adapter
    finally:
        rig.finish()


def test_cancel_never_starts_host_or_resumes_cold_session(sdk):
    rig, adapter = sdk
    assert adapter.cancel("cold", runtime_epoch="epoch-old", turn=0) == {"cancelled": False, "reason": "stale"}
    assert adapter.cancel("cold", runtime_epoch="epoch-current", turn=0) == {"cancelled": False, "reason": "idle"}
    assert rig.factory_calls == 0 and rig.events == []
    adapter.close()
    with pytest.raises(DshRuntimeError, match="closed"):
        adapter.cancel("cold", runtime_epoch="epoch-current", turn=0)


def test_prompt_request_id_blocks_and_cancel_use_generic_request_once(sdk):
    rig, adapter = sdk
    adapter.start()
    calls = []

    def request(method, params, *, response_model, **options):
        calls.append((method, params, options))
        return response_model.model_validate({"messageId": "durable-message"} if method == "session/prompt" else {"cancelled": True})

    adapter.client.request = request
    assert adapter.dispatch("A", "question", action="start", request_id="browser-request") == "durable-message"
    assert adapter.cancel("A", runtime_epoch="epoch-current", turn=7) == {"cancelled": True}
    assert calls == [
        ("session/prompt", {"sessionId": "A", "contentBlocks": [{"type": "text", "text": "question"}], "requestId": "browser-request"}, {}),
        ("session/cancel", {"sessionId": "A", "runtime_epoch": "epoch-current", "turn": 7}, {}),
    ]
    assert rig.events.count("start_session") == 1 and "resume_session" not in rig.events


def test_timeout_does_not_retry_prompt_or_cancel(sdk):
    rig, adapter = sdk
    adapter.start()
    calls = []
    error = TimeoutError("controlled uncertain response")

    def request(method, *args, **kwargs):
        calls.append(method)
        raise error

    adapter.client.request = request
    for invoke in [lambda: adapter.dispatch("A", "question", action="start", request_id="R"),
                   lambda: adapter.cancel("A", runtime_epoch="epoch-current", turn=1)]:
        with pytest.raises(TimeoutError) as caught:
            invoke()
        assert caught.value is error
    assert calls == ["session/prompt", "session/cancel"]


@pytest.mark.parametrize("turn", [-1, True, 1.5, 2**53, None])
def test_invalid_cancel_target_has_no_io(sdk, turn):
    rig, adapter = sdk
    with pytest.raises(ValueError):
        adapter.cancel("A", runtime_epoch="epoch-current", turn=turn)
    assert rig.factory_calls == 0


def test_epoch_is_explicit_in_actual_clean_child_environment(sdk):
    rig, adapter = sdk
    capture = rig.config.workspace.parent / "capture-epoch"
    capture.write_text('#!/bin/sh\n/usr/bin/printenv AIOPS_DSH_RUNTIME_EPOCH\n')
    capture.chmod(0o700)
    rig.config = replace(rig.config, dsh_bin=capture)
    adapter = build(rig)
    adapter.start()
    options = rig.request_options
    env = {**options["env"], "DSH_HOME": str(rig.config.dsh_home)}
    assert subprocess.check_output([options["dsh_bin"]], env=env, text=True).strip() == "epoch-current"
