"""Public runtime concurrency with controlled SDK I/O; no native/model startup."""
from concurrent.futures import ThreadPoolExecutor
import threading
from types import SimpleNamespace

import pytest

from aiops.contracts.dsh_model_provider import ProviderRevision
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig
from apps.aiops_dsh_runtime.service import RuntimeService, RuntimeErrorResponse


class ReadSDK:
    alive = True

    def __init__(self):
        self.entered, self.release = threading.Event(), threading.Event()
        self.closing, self.close_release = threading.Event(), threading.Event()
        self.calls = []

    def start(self):
        pass

    def close(self):
        self.closing.set()
        assert self.close_release.wait(3), "SDK close was not released"

    def query(self, native_id, *, kind="view", **_kwargs):
        self.calls.append(kind)
        if kind == "history":
            self.entered.set()
            assert self.release.wait(3), "History read was not released"
            return {"native_id": native_id, "events": [], "has_more": False, "next_seq": None}
        return {"native_id": native_id, "execution": "not_started", "last_seq": -1}


def runtime_for(tmp_path):
    instances = []

    def sdk_factory(_config):
        sdk = ReadSDK()
        instances.append(sdk)
        return sdk

    class Transport:
        base_url, marker = "http://127.0.0.1:1/v1", "synthetic-marker"

        def __init__(self, *_args, **_kwargs):
            pass

        def start(self):
            pass

        def close(self):
            pass

    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=tmp_path / "home", workspace=tmp_path / "work"),
        SimpleNamespace(require_allowed=lambda *_args: None), sdk_factory=sdk_factory, transport_factory=Transport)
    service = RuntimeService(runtime, verify_profile=lambda: "a" * 64)
    service.start()
    return service, instances


def test_parallel_history_and_view_do_not_report_a_configuration_switch(tmp_path):
    service, instances = runtime_for(tmp_path)
    sdk = instances[0]
    with ThreadPoolExecutor(max_workers=2) as workers:
        history = workers.submit(service.history, "synthetic-native")
        try:
            assert sdk.entered.wait(1)
            epoch = service.health()["runtime_epoch"]
            assert service.health()["ready"] is True
            view = workers.submit(service.view, "synthetic-native")
            assert view.result(timeout=1)["execution"] == "not_started"
            assert service.health()["runtime_epoch"] == epoch
        finally:
            sdk.release.set()
            sdk.close_release.set()
            service.close()
        assert history.result(timeout=1)["events"] == []
    assert sdk.calls == ["history", "view"] and len(instances) == 1


@pytest.mark.parametrize("change", ["activate", "deactivate", "close"])
def test_sdk_lifecycle_waits_for_existing_read_and_rejects_reads_during_switch(tmp_path, change):
    service, instances = runtime_for(tmp_path)
    sdk = instances[0]
    revision = ProviderRevision("revision", "http://fixture:80/v1", "cluster_internal", "model", 10, "synthetic-key")
    with ThreadPoolExecutor(max_workers=2) as workers:
        history = workers.submit(service.history, "synthetic-native")
        try:
            assert sdk.entered.wait(1)
            operation = getattr(service, change)
            changed = workers.submit(operation, revision) if change == "activate" else workers.submit(operation)
            assert not sdk.closing.wait(0.05), "SDK must not close underneath an admitted read"
            sdk.release.set()
            assert sdk.closing.wait(1)
            with pytest.raises(RuntimeErrorResponse) as unavailable:
                service.view("synthetic-native")
            assert unavailable.value.status == 503 and unavailable.value.code == "runtime_unavailable"
            assert sdk.calls == ["history"]
            sdk.close_release.set()
            assert history.result(timeout=1)["events"] == []
            changed.result(timeout=1)
            if change != "close":
                assert service.health()["ready"] is True
                assert service.view("synthetic-native")["execution"] == "not_started"
        finally:
            sdk.release.set()
            for instance in instances:
                instance.close_release.set()
            service.close()
