"""Pure validation, identity digest and native content preparation for one input."""
from __future__ import annotations

import base64
import hashlib
from copy import deepcopy
from dataclasses import dataclass

from aiops.contracts.dsh import (
    DshContractError,
    canonical_json,
    decode_cursor,
    validate,
)

from .change_planning import PlanningInputTooLarge, check_input_budget, compose_prompt


class InputPreparationError(ValueError):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


@dataclass(frozen=True)
class ValidatedInput:
    value: dict
    tool_grant: dict | None
    planning_prompt: str | None

    @property
    def planning(self):
        return self.value.get("purpose") == "change_plan"

    def digest(self, native_id):
        digest_input = {"native_id": native_id, "input": self.value}
        if self.tool_grant is not None:
            digest_input["grant_sha256"] = hashlib.sha256(canonical_json(self.tool_grant)).hexdigest()
        return hashlib.sha256(canonical_json(digest_input)).hexdigest()


@dataclass(frozen=True)
class PreparedInput:
    prompt: str
    images: list
    required_images: int
    before_seq: int


def validate_input(value, *, tool_grant=None):
    planning = isinstance(value, dict) and value.get("purpose") == "change_plan"
    try:
        if tool_grant is not None:
            if planning:
                raise ValueError("ChangePlan cannot carry a tool grant")
            tool_grant = validate("DshToolGrant", tool_grant)
        if planning:
            check_input_budget(value)
        value = validate("DshRuntimeInput", deepcopy(value))
        planning_prompt = compose_prompt(value) if planning else None
    except PlanningInputTooLarge as exc:
        raise InputPreparationError(413, "planning_input_too_large", "Planning input exceeds size limit") from exc
    except (DshContractError, ValueError, TypeError, RecursionError, OverflowError) as exc:
        raise InputPreparationError(400, "invalid_request", "Invalid runtime input") from exc
    return ValidatedInput(value, tool_grant, planning_prompt)


def prepare_native_input(request, native_id, state, *, runtime_epoch, image_input_supported):
    value, planning_prompt = request.value, request.planning_prompt
    operation_id = value["operation_id"]
    images = []
    for item in value.get("attachments", []):
        if item["kind"] != "image":
            continue
        try:
            raw = base64.b64decode(item["data"], validate=True)
            if (not raw or base64.b64encode(raw).decode() != item["data"]
                    or hashlib.sha256(raw).hexdigest() != item["sha256"]):
                raise ValueError("Invalid image digest or encoding")
        except ValueError:
            raise InputPreparationError(400, "invalid_request", "Invalid image encoding") from None
        images.append({"type": "image", "data": item["data"], "mimeType": item["content_type"]})
    required_images = state.get("image_count", 0) + len(images)
    if required_images and not image_input_supported:
        raise InputPreparationError(409, "image_input_unsupported", "Current model does not accept images")
    if required_images and state.get("image_offloaded"):
        raise InputPreparationError(409, "image_delivery_incomplete", "Native image context was offloaded; start a new Chat")
    execution, last_seq = state["execution"], state["last_seq"]
    if value["action"] == "start":
        if execution != "not_started":
            raise InputPreparationError(409, "input_in_progress", "Native session already started")
    else:
        try:
            cursor = decode_cursor(value["expected_cursor"], native_id=native_id, runtime_epoch=runtime_epoch)
        except DshContractError as exc:
            raise InputPreparationError(409, "stale_cursor", "Invalid or stale native cursor") from exc
        if cursor["seq"] != last_seq:
            raise InputPreparationError(409, "stale_cursor", "Native progress changed")
        if execution not in {"completed", "interrupted", "failed"}:
            raise InputPreparationError(409, "input_in_progress", "Native state does not allow continuation")
    prompt = planning_prompt or canonical_json({"aiops_input_v1": True, "operation_id": operation_id,
                             "model_revision": value["model_revision"],
                             "runtime_epoch": value["runtime_epoch"], "profile_digest": value["profile_digest"],
                             "capacity_class": value["capacity_class"],
                             "content": value["content"], "facts": value["facts"],
                             **({"purpose": "chat", "untrusted_attachments": [
                                 {key: val for key, val in item.items() if key != "data"}
                                 for item in value["attachments"]]}
                                if value.get("purpose") == "chat" else {})}).decode()
    if images and len(canonical_json([{"type": "text", "text": prompt}, *images])) > 8 * 1024 * 1024:
        raise InputPreparationError(413, "native_input_too_large", "Native content blocks exceed 8MiB")
    return PreparedInput(prompt, images, required_images, last_seq)
