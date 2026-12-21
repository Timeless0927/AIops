"""Deterministic SDK seams and real local parent relay; no native/model startup."""

import base64
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshSdkAdapter
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from aiops.contracts.dsh_model_provider import ProviderRevision
from apps.aiops_dsh_runtime.service import RuntimeService, RuntimeErrorResponse
from test_dsh_model_transport import KEY, relay, request, revision, upstream
from test_dsh_runtime_service import Adapter, DIGEST, input_for
from image_input_fixtures import PNG, image_attachment


def image_body(*, count=1, text="image context"):
    content = [{"type": "text", "text": text}] + [{"type": "image_url", "image_url": {
        "url": "data:image/png;base64," + base64.b64encode(PNG).decode()}} for _ in range(count)]
    return json.dumps({"model": "approved-model", "messages": [{"role": "user", "content": content}], "stream": True}).encode()


def test_parent_forwards_image_bytes_with_parent_key_and_observes_delivery():
    body = image_body()
    with upstream() as (port, calls), relay(replace(revision(port), image_input_supported=True)) as transport:
        transport.begin_turn(1)
        assert request(transport, body=body)[0] == 200
        assert transport.wait_for_results(1)
        assert transport.image_delivery() == {"state": "complete", "error_code": None}
        assert calls[0]["body"] == body
        delivered = json.loads(calls[0]["body"])["messages"][0]["content"][1]["image_url"]["url"]
        assert hashlib.sha256(base64.b64decode(delivered.partition(",")[2])).hexdigest() == hashlib.sha256(PNG).hexdigest()
        assert calls[0]["headers"]["Authorization"] == "Bearer " + KEY
        assert transport.marker not in str(calls)


@pytest.mark.parametrize("mode", ["omitted", "partial", "text_only", "oversize", "remote_url"])
def test_parent_rejects_actual_omission_or_body_limit_before_upstream(mode):
    with upstream() as (port, calls), relay(replace(revision(port), image_input_supported=mode != "text_only")) as transport:
        transport.begin_turn(2 if mode == "partial" else 1)
        body = image_body(count=0 if mode == "omitted" else 1, text=
            "[image omitted to fit request image limits; Normalized copy /private/tmp/native/image.png]" if mode == "omitted" else "Image context")
        if mode == "oversize":
            body = image_body(text="x" * (4 * 1024 * 1024))
        if mode == "remote_url":
            value = json.loads(body)
            value["messages"][0]["content"][1]["image_url"]["url"] = "file:///private/tmp/native/image.png"
            body = json.dumps(value).encode()
        status, _headers, response = request(transport, body=b"", headers={"Content-Length": str(len(body))}) if mode == "oversize" else request(transport, body=body)
        assert status == (413 if mode == "oversize" else 409)
        code = "model_request_too_large" if mode == "oversize" else "image_input_unsupported" if mode == "text_only" else "image_delivery_incomplete"
        assert json.loads(response)["error"]["code"] == code
        assert calls == [] and transport.image_delivery() == {"state": "failed", "error_code": code}
        assert b"/private/" not in response


@pytest.mark.parametrize("has_new_image", [False, True])
def test_runtime_current_revision_rejects_text_only_even_for_old_images(has_new_image):
    adapter = Adapter()
    adapter.active_model_revision = "revision-1"
    adapter.projection = {"image_count": 0 if has_new_image else 1}
    owner = SimpleNamespace(provider_for_new_job=lambda: SimpleNamespace(revision="revision-1", image_input_supported=False))
    service = RuntimeService(adapter, verify_profile=lambda: DIGEST, model_provider=owner)
    value = {**input_for(service), "purpose": "chat", "facts": [], "attachments": [image_attachment()] if has_new_image else []}
    try:
        with pytest.raises(RuntimeErrorResponse) as denied:
            service.submit("native-1", value)
        assert denied.value.code == "image_input_unsupported" and adapter.dispatched == []
        assert service.drain(0)
    finally:
        service.close()


@pytest.mark.parametrize("delivery", ["complete", "failed", "unknown"])
def test_runtime_delivery_is_exactly_associated_and_not_inferred_from_completed(delivery, tmp_path):
    class ImageAdapter(Adapter):
        active_model_revision = "revision-1"

        def dispatch(self, identifier, content, *, action, images=(), required_images=0):
            self.images, self.required = images, required_images
            return super().dispatch(identifier, content, action=action)

        def wait(self, identifier):
            super().wait(identifier)
            self.execution = "failed" if delivery == "failed" else "completed"
            self.projection = {**self.projection, "image_count": 1, "input_operation_id": "operation-1", "model_revision": "revision-1",
                "input_seq": 0, "turn_start_seq": 1, "turn_end_seq": 10}

        def image_delivery(self):
            return {"state": delivery, "error_code": "image_delivery_incomplete" if delivery == "failed" else None}

    adapter = ImageAdapter()
    from test_dsh_input_delivery import admission_case
    adapter.reason = 'provider_unavailable' if delivery == 'failed' else None
    service = admission_case(tmp_path, adapter=adapter)[0]
    value = {**input_for(service), "purpose": "chat", "facts": [], "attachments": [image_attachment()]}
    try:
        assert service.submit("native-1", value)[0] == 202
        envelope = json.loads(adapter.dispatched[0][1])
        assert "data" not in envelope["untrusted_attachments"][0]
        assert adapter.images == [{"type": "image", "data": image_attachment()["data"], "mimeType": "image/png"}]
        assert adapter.required == 1
        adapter.released.set()
        assert service.drain(.1) is (delivery != "unknown")
        outcome = service.view("native-1")["image_delivery"]
        assert outcome["state"] == delivery and outcome["operation_id"] == "operation-1"
        assert outcome["model_revision"] == "revision-1" and outcome["runtime_epoch"] == service.runtime_epoch
        assert outcome["native_id"] == "native-1" and outcome["turn_end_seq"] == 10
    finally:
        service.close()


def test_sdk_receives_official_content_blocks_and_only_marker(tmp_path):
    calls, holder = [], []
    patch = tmp_path / "history.patch.yml"
    patch.write_text("[]")
    history = SimpleNamespace(prepare=lambda: patch, close=lambda: None,
                              query=lambda *_args, **_kwargs: {"native_id": "native-1"})

    def factory(**kwargs):
        holder.append(kwargs)
        return SimpleNamespace(start=lambda: None, close=lambda: None, start_session=lambda _id: object(),
            client=SimpleNamespace(session_prompt=lambda identifier, blocks: calls.append((identifier, blocks)) or "receipt"))

    config = DshRuntimeConfig(dsh_home=tmp_path / "home", workspace=tmp_path / "work", native_openai=True,
        image_input_supported=True, base_url="http://127.0.0.1:1/v1", api_key="child-marker", dsh_bin="/bin/true")
    adapter = DshSdkAdapter(config, harness_factory=factory, history_bridge=history, version_provider=lambda _name: "0.2.1rc2")
    try:
        adapter.start()
        image = {"type": "image", "data": image_attachment()["data"], "mimeType": "image/png"}
        assert adapter.dispatch("native-1", "untrusted context", action="start", images=[image]) == "receipt"
        assert calls == [("native-1", [{"type": "text", "text": "untrusted context"}, image])]
        route = next(Path(name).read_text() for name in holder[0]["patches"] if str(name).endswith("model-route.patch.yml"))
        assert "input: [text, image]" in route and KEY not in str(holder)
        assert holder[0]["env"]["AIOPS_MODEL_API_KEY"] == "child-marker"
    finally:
        adapter.close()


@pytest.mark.parametrize("delivery,expected", [("complete", True), ("failed", False)])
def test_provider_vision_probe_requires_parent_image_delivery(tmp_path, delivery, expected):
    """A revision's image flag is trusted only after the parent observes the image turn."""
    calls, configs = [], []

    class Targets:
        def require_allowed(self, *_args):
            return None

    class Transport:
        base_url = "http://127.0.0.1:39001/v1"
        marker = "parent-marker"

        def __init__(self, _revision, _targets, *, on_result):
            self._on_result = on_result

        def start(self):
            return None

        def close(self):
            return None

        def begin_turn(self, required_images):
            assert required_images == 1

        def wait_for_results(self, *, timeout_seconds):
            assert timeout_seconds in {0, 2}
            self._on_result(None)
            return True

        def image_delivery(self):
            return {"state": delivery, "error_code": None if delivery == "complete" else "image_delivery_incomplete"}

    class SDK:
        def __init__(self, config):
            self.config = config

        def start(self):
            return None

        def close(self):
            return None

        def dispatch(self, identifier, _prompt, *, action, images):
            assert action == "start" and len(images) == 1
            calls.append((identifier, images))

        def wait(self, _identifier):
            return None

        def query(self, _identifier, **kwargs):
            if kwargs.get("kind") == "history":
                return {"events": [
                    {"type": "tool_call", "display": {"tool_name": "readiness_probe"}},
                    {"type": "tool_result", "display": {"summary": "Native tool completed"}},
                ]}
            return {"execution": "completed", "result": {"text": '{"nonce":"probe"}'}}

    def sdk_factory(config):
        configs.append(config)
        return SDK(config)

    config = DshRuntimeConfig(dsh_home=tmp_path / "home", workspace=tmp_path / "work")
    runtime = NativeModelRuntime(config, Targets(), transport_factory=Transport, sdk_factory=sdk_factory)
    revision = ProviderRevision("vision-revision", "http://fixture:39001/v1", "cluster_internal", "model", 10, "real-parent-key", image_input_supported=True)
    try:
        result = runtime.probe(revision, "probe")
        assert result.ok is expected
        if expected:
            assert result.image_input_supported is True
            assert calls and configs[0].image_input_supported is True and configs[0].api_key == "parent-marker"
        else:
            assert result.reason_code == "invalid_response"
    finally:
        runtime.close()


def test_runtime_barrier_failure_cannot_complete_image_delivery(tmp_path):
    """A completed native turn stays unknown when the parent response barrier fails."""
    class Targets:
        def require_allowed(self, *_args):
            return None

    class SDK:
        alive = True
        def __init__(self, _config):
            self.dispatched = False

        def start(self):
            return None

        def close(self):
            return None

        def dispatch(self, _native_id, content, **_kwargs):
            self.dispatched = True
            self.envelope = json.loads(content)

        def wait(self, _identifier):
            return None

        def query(self, identifier, **kwargs):
            if kwargs.get("kind") == "preflight" or not self.dispatched:
                return {"native_id": identifier, "execution": "not_started", "last_seq": -1}
            return {"native_id": identifier, "execution": "completed", "last_seq": 3,
                    "input_runtime_epoch": self.envelope["runtime_epoch"], "input_profile_digest": self.envelope["profile_digest"],
                    "capacity_class": self.envelope["capacity_class"],
                    "input_operation_id": "operation-1", "model_revision": "revision-1",
                    "input_seq": 0, "turn_start_seq": 1, "turn_end_seq": 3,
                    "result": {"text": "must be suppressed", "fact_refs": []}}

    class Transport:
        base_url, marker = "http://127.0.0.1:39002/v1", "parent-marker"
        def __init__(self, _revision, _targets, *, on_result):
            self._on_result = on_result

        def start(self):
            return None

        def close(self):
            return None

        def begin_turn(self, required_images):
            assert required_images == 1

        def wait_for_results(self, *, timeout_seconds):
            assert timeout_seconds in {0, 2}
            return False

        def image_delivery(self):
            return {"state": "complete", "error_code": None}

    config = DshRuntimeConfig(dsh_home=tmp_path / "home", workspace=tmp_path / "work")
    runtime = NativeModelRuntime(config, Targets(), transport_factory=Transport, sdk_factory=SDK)
    revision = ProviderRevision("revision-1", "http://fixture:39002/v1", "cluster_internal", "model", 10, "parent-key", image_input_supported=True)
    from test_dsh_input_delivery import admission_case
    service = admission_case(tmp_path, adapter=runtime)[0]
    image = image_attachment()
    value = {"capacity_class": "interactive", "operation_id": "operation-1", "model_revision": "revision-1", "action": "start",
             "content": "image context", "facts": [], "attachments": [image], "purpose": "chat",
             "expected_cursor": None, "runtime_epoch": service.runtime_epoch, "profile_digest": service.profile_digest}
    try:
        runtime.start()
        runtime.activate(revision)
        assert service.submit("native-1", value)[0] == 202
        assert not service.drain(.05)
        view = service.view("native-1")
        assert view["execution"] == "unknown"
        assert view["image_delivery"] == {
            "state": "unknown", "error_code": None,
            "operation_id": "operation-1", "native_id": "native-1", "model_revision": "revision-1",
            "runtime_epoch": service.runtime_epoch, "turn_end_seq": 3,
        }
        assert "result" not in view
    finally:
        service.close()
