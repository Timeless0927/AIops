"""SDK wait overrides stay local to the caller; default calls keep revision T."""
from dataclasses import replace
from concurrent.futures import Future
import threading
from types import SimpleNamespace

import pytest
from test_dsh_sdk_adapter_lifecycle import Rig
from test_dsh_runtime_capacity import CapacityIO, capacity_input
from test_dsh_input_delivery import admission_case

from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.service import RuntimeErrorResponse, RuntimeService
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig


@pytest.fixture
def waiting_adapter(tmp_path):
    rig = Rig(tmp_path)
    rig.config = replace(rig.config, request_timeout_seconds=120.0)
    adapter = rig.adapter()
    try:
        adapter.start()
        calls = []

        def request(method, params, *, response_model, **options):
            calls.append((method, params, options))
            return response_model()

        rig.harnesses[0].connection.request = request
        yield adapter, calls
    finally:
        rig.finish()


def test_explicit_wait_budget_does_not_change_default_or_sdk_configuration(waiting_adapter):
    adapter, calls = waiting_adapter
    adapter.wait("business", timeout_seconds=900.0)
    adapter.wait("default")
    adapter.wait("explicit-none", timeout_seconds=None)
    assert calls == [
        ("session/wait", {"sessionId": "business"}, {"timeout_seconds": 900.0}),
        ("session/wait", {"sessionId": "default"}, {}),
        ("session/wait", {"sessionId": "explicit-none"}, {}),
    ]
    assert adapter.config.request_timeout_seconds == 120.0


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("-inf"), float("nan"), True, "900"])
def test_invalid_explicit_wait_budget_never_reaches_sdk(waiting_adapter, timeout):
    adapter, calls = waiting_adapter
    with pytest.raises(ValueError, match="finite and positive"):
        adapter.wait("business", timeout_seconds=timeout)
    assert calls == []


def test_wait_propagates_client_timeout_without_retry(waiting_adapter):
    adapter, calls = waiting_adapter
    error = TimeoutError("controlled client deadline")

    def request(method, params, *, response_model, **options):
        calls.append((method, params, options))
        raise error

    adapter.client.request = request
    with pytest.raises(TimeoutError) as caught:
        adapter.wait("business", timeout_seconds=900.0)
    assert caught.value is error
    assert calls == [("session/wait", {"sessionId": "business"}, {"timeout_seconds": 900.0})]


@pytest.mark.parametrize("expires", [False, True], ids=["long-turn-completes", "deadline-keeps-owner"])
def test_business_wait_budget_through_native_execution_and_admission(tmp_path, waiting_adapter, expires):
    """A virtual client deadline controls I/O; this is not old-E causal evidence."""
    adapter, calls = waiting_adapter
    io = CapacityIO()
    original_factory = io.sdk
    entered, release = threading.Event(), threading.Event()
    elapsed, http_budgets, timeouts = [], [], []
    completion = Future()

    def request(method, params, *, response_model, timeout_seconds):
        calls.append((method, params, {"timeout_seconds": timeout_seconds}))
        entered.set()
        assert release.wait(3)
        now = 0.0
        for duration in ([80.0, 80.0] if not expires else [80.0] * 12):
            http_budgets.append(adapter.config.request_timeout_seconds)
            now += min(duration, timeout_seconds - now)
            elapsed.append(now)
            if now >= timeout_seconds:
                # Future owns the actual timeout exception at this controlled deadline.
                return completion.result(timeout=0)
            io.transports[0].result(None)
        completion.set_result({})
        return response_model.model_validate(completion.result(timeout=0))

    def factory(config):
        sdk = original_factory(config)
        original_wait = sdk.wait

        def wait(native_id, *, timeout_seconds=None):
            try:
                adapter.wait(native_id, timeout_seconds=timeout_seconds)
            except TimeoutError as error:
                timeouts.append(error)
                raise
            sdk.release.set()
            original_wait(native_id, timeout_seconds=timeout_seconds)

        sdk.wait = wait
        return sdk

    adapter.client.request = request
    _, _, deliveries, provider = admission_case(tmp_path / "business")
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=tmp_path / "home", workspace=tmp_path / "work"),
        SimpleNamespace(require_allowed=lambda *_: None), sdk_factory=factory,
        transport_factory=io.transport, tool_proxy_factory=io.proxy)
    service = RuntimeService(runtime, verify_profile=lambda: "a" * 64,
        model_provider=provider, image_receipts=deliveries)
    service.start()
    service.activate(provider.provider_for_new_job())
    try:
        value = capacity_input(service, "interactive")
        assert service.submit("A", value)[0] == 202
        assert entered.wait(1)
        release.set()
        assert service.drain(1) is (not expires)
        row = deliveries.lookup_operation(value["operation_id"])
        if expires:
            assert len(timeouts) == 1 and elapsed[-1] == 900.0
            assert service.view("A")["execution"] == "unknown"
            assert service.snapshot()["interactive"]["unknown"] == 1
            assert service.snapshot()["interactive"]["occupied"] == 1
            assert row["outcome"] == "pending" and row["quiesced"] == 0
            assert row["parent_admitted"] is None and row["provider_applied"] == 0
            io.transports[0].result(None)  # Late parent response cannot reopen wait.
            io.writers["A"].release.set()
            with pytest.raises(RuntimeErrorResponse), service.management_guard():
                pytest.fail("unknown retains management barrier")
            assert not service.drain(0)
            assert service.view("A")["execution"] == "unknown"
        else:
            assert timeouts == []
            assert 120.0 < elapsed[-1] < 900.0
            assert service.view("A")["execution"] == "completed"
            assert (row["outcome"], row["quiesced"], row["provider_applied"]) == ("complete", 1, 1)
            assert row["parent_admitted"] == row["parent_settled"] == 2
            assert row["parent_failed"] == 0
            assert service.snapshot()["interactive"]["occupied"] == 0
            assert service.submit("A", value)[0] == 200
        assert all(budget == 120.0 and 80.0 < budget for budget in http_budgets)
        assert len(calls) == len(io.prompts) == 1
        assert calls[0][2] == {"timeout_seconds": 900.0}
    finally:
        release.set()
        for writer in io.writers.values():
            writer.release.set()
        service.close()


def test_active_provider_patch_explicitly_aligns_idle_without_enabling_retry(tmp_path):
    import yaml
    rig = Rig(tmp_path)
    rig.config = replace(rig.config, native_openai=True, request_timeout_seconds=120,
                         base_url='http://127.0.0.1:1/v1', api_key='synthetic-only')
    adapter = rig.adapter()
    try:
        adapter.start()
        patch = yaml.safe_load((rig.config.resolved_runtime_dir / 'model-route.patch.yml').read_text())
        assert next(block for block in patch if block.get('id') == 'llm-retry')['disabled'] is True
        provider = next(block for block in patch if 'insert' in block)['insert'][0]['config']['providers'][rig.config.provider]
        assert provider['streamIdleTimeoutMs'] == 150000
        assert provider['retryPolicy'] == {'mode': 'normal', 'maxRetries': 0}
        assert 'timeoutMs' not in provider
    finally:
        rig.finish()
