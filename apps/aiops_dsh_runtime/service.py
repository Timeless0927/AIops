"""Safe native display projections over the Admission input lifecycle."""
from __future__ import annotations

from aiops.contracts.dsh import decode_cursor, encode_cursor, validate, DshContractError
from aiops.contracts.dsh_change_planning import PLANNING_QUERY_KIND
from .admission import Admission, RuntimeErrorResponse


class RuntimeService:
    """Keep the public runtime facade; Admission alone owns mutable lifecycle state."""

    def __init__(self, adapter, *, verify_profile, model_provider=None, image_receipts=None, operations=None, policy=None):
        self.adapter = adapter
        self.verify_profile = verify_profile
        self.model_provider = model_provider
        self.image_receipts = image_receipts
        operations = operations or getattr(adapter, "operations", None)
        self._admission = Admission(adapter, verify_profile=verify_profile,
            model_provider=model_provider, image_receipts=image_receipts,
            operations=operations, policy=policy)
        self.profile_digest = self._admission.profile_digest
        # Publish the existing lifecycle interface directly from its sole owner.
        self.submit = self._admission.submit
        self.management_guard = self._admission.management_guard
        self.start_management_task = self._admission.start_management_task
        self.activate = self._admission.activate
        self.deactivate = self._admission.deactivate
        self.runtime_state = self._admission.runtime_state
        self.start = self._admission.start
        self.close = self._admission.close
        self.begin_shutdown = self._admission.begin_shutdown
        self.drain = self._admission.drain
        self.health = self._admission.health
        self.web_epoch = self._admission.web_epoch
        self.snapshot = self._admission.snapshot

    @property
    def runtime_epoch(self):
        return self._admission.runtime_epoch

    @runtime_epoch.setter
    def runtime_epoch(self, value):
        self._admission.runtime_epoch = value

    def cancel(self, native_id, payload):
        value = validate("DshRuntimeCancel", payload)
        if value["runtime_epoch"] != self.runtime_epoch:
            return {"cancelled": False, "reason": "stale"}
        return validate("DshCancelResult", self.adapter.cancel(native_id,
            runtime_epoch=value["runtime_epoch"], turn=value["turn"]))

    def change_plan_result(self, native_id):
        native = self._admission.query(native_id, kind=PLANNING_QUERY_KIND)
        return self._validate_response("DshRuntimeChangePlanView", {
            **{key: value for key, value in native.items() if key != "last_seq"},
            "runtime_epoch": self.runtime_epoch,
        })

    def view(self, native_id):
        native = self._admission.query(native_id)
        result = {"native_id": native_id, "runtime_epoch": self.runtime_epoch,
                  "input_runtime_epoch": native.get("input_runtime_epoch"),
                  "input_profile_digest": native.get("input_profile_digest"),
                  "capacity_class": native.get("capacity_class"),
                  "model_revision": native.get("model_revision"),
                  "input_operation_id": native.get("input_operation_id"),
                  "input_seq": native.get("input_seq", -1),
                  "turn_start_seq": native.get("turn_start_seq", -1),
                  "turn_end_seq": native.get("turn_end_seq", -1),
                  "profile_digest": self.profile_digest, "execution": native["execution"],
                  **{key: native[key] for key in ("client_request_id", "message_id") if key in native},
                  "stop_reason": native.get("stop_reason"),
                  "cursor": encode_cursor(native_id, self.runtime_epoch, native["last_seq"])}
        if "result" in native:
            result["result"] = native["result"]
        if result["execution"] != "not_started" and not (
                result["input_operation_id"] and result["model_revision"] and result["input_runtime_epoch"]
                and result["input_profile_digest"] and result["capacity_class"] in {"interactive", "alert"}):
            result.update(execution="unknown", stop_reason=None)
            result.pop("result", None)
        if self.image_receipts is not None and self.image_receipts.pending_after(native_id, native["last_seq"]) and result["execution"] != "running":
            result.update(execution="unknown")
            result.pop("result", None)
        requires_images, observed_delivery = self._admission.image_delivery_for(native)
        stored = self.image_receipts.project(native_id, native) if self.image_receipts is not None else None
        if native.get("image_count", 0) or requires_images or stored is not None:
            delivery = {"state": "pending" if native["execution"] == "running" else "unknown", "error_code": None}
            if self.image_receipts is not None:
                delivery = stored or delivery
            elif observed_delivery is not None:
                delivery = observed_delivery
            result["image_delivery"] = {**delivery, "operation_id": native.get("input_operation_id"),
                "native_id": native_id, "model_revision": native.get("model_revision"),
                "runtime_epoch": delivery.get("runtime_epoch") or self.runtime_epoch, "turn_end_seq": native.get("turn_end_seq", -1)}
            if native.get("input_profile_digest"):
                result["profile_digest"] = native["input_profile_digest"]
            if delivery["state"] != "complete":
                result.pop("result", None)
                if delivery["state"] == "failed":
                    result["execution"] = "failed"
                    if delivery.get('error_code') == 'model_request_timeout':
                        result['stop_reason'] = 'model_request_timeout'
                elif result["execution"] != "running":
                    result["execution"] = "unknown"
        if result["execution"] != "failed":
            result["stop_reason"] = None
        return self._validate_response("DshRuntimeView", result)

    def history(self, native_id, *, after=None, limit=50):
        after_seq = -1
        if after is not None:
            try:
                after_seq = decode_cursor(after, native_id=native_id, runtime_epoch=self.runtime_epoch)["seq"]
            except DshContractError as exc:
                raise RuntimeErrorResponse(400, "invalid_request", "Invalid history cursor") from exc
        result = self._admission.query(native_id, kind="history", after_seq=after_seq, limit=limit)
        for event in result["events"]:
            if event["type"] not in {"input", "answer"} or not event["display"].get("text"):
                continue
            turns = [turn for turn in result.get("turn_proofs", [])
                     if turn.get("native_id") == native_id
                     and turn.get("input_operation_id") == event["display"].get("input_id")
                     and turn.get("turn_start_seq", -1) < turn.get("input_seq", -1) < turn.get("turn_end_seq", -1)
                     and (event["seq"] == turn["input_seq"] if event["type"] == "input"
                          else turn["input_seq"] < event["seq"] < turn["turn_end_seq"])]
            if len(turns) != 1 or turns[0].get("execution") != "completed" or not turns[0].get("model_revision"):
                continue
            turn = turns[0]
            delivery = self.image_receipts.project(native_id, turn) if self.image_receipts is not None else None
            if (turn.get("image_count", 0) and delivery is None
                    or delivery is not None and delivery["state"] != "complete"):
                continue
            event["handoff_proof"] = {"input_id": turn["input_operation_id"], "model_revision": turn["model_revision"],
                                      **{key: turn[key] for key in ("input_seq", "turn_start_seq", "turn_end_seq")}}
        if self.image_receipts is not None:
            for event in result["events"]:
                if event["type"] != "answer":
                    continue
                turns = [turn for turn in result.get("turn_proofs", [])
                         if turn.get("input_operation_id") == event["display"].get("input_id")
                         and turn.get("input_seq", -1) < event["seq"] < turn.get("turn_end_seq", -1)]
                turn = turns[0] if len(turns) == 1 else {"input_operation_id": event["display"].get("input_id"),
                                                       "image_count": result.get("image_count", 0)}
                delivery = self.image_receipts.project(native_id, turn)
                if delivery is not None and delivery["state"] != "complete":
                    event.pop("handoff_proof", None)
                    event.update(type="status", display={key: value for key, value in event["display"].items() if key != "text"})
                    event["display"]["summary"] = "Image delivery is unconfirmed; no analysis answer available"
        page = {"native_id": native_id, "events": result["events"], "has_more": result["has_more"],
                "next_cursor": encode_cursor(native_id, self.runtime_epoch, result["next_seq"])
                if result["next_seq"] is not None else None}
        return self._validate_response("DshRuntimeHistory", page)

    def trace(self, native_id, *, event_seq=None):
        result = self._admission.query(native_id, kind="trace", event_seq=event_seq, limit=100)
        return self._validate_response("DshRuntimeTrace", {"native_id": native_id,
                                        "nodes": result["nodes"], "has_more": result["has_more"]})

    @staticmethod
    def _validate_response(name, value):
        try:
            return validate(name, value)
        except DshContractError as exc:
            raise RuntimeErrorResponse(502, "invalid_runtime_response", "Native projection violates the contract") from exc
