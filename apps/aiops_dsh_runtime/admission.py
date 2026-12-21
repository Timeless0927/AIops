"""Own the two reserved capacity classes and exact native input lifecycle."""
from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
import threading
from time import monotonic
from .lifecycle_operations import LifecycleOperations
from .lifecycle_budget import LifecyclePolicy, Deadline, DeadlineExpired
import uuid

from aiops.contracts.dsh import validate
from .native_history import NativeHistoryError
from .input_delivery import ImageDeliveryConflict
from .input_preparation import InputPreparationError, prepare_native_input, validate_input
from aiops.contracts.dsh_change_planning import PLANNING_QUERY_KIND
from .change_planning import (
    empty_projection, proves_terminal,
)


class RuntimeErrorResponse(RuntimeError):
    def __init__(self, status: int, code: str, message: str, operation_id: str | None = None, *, admission=None):
        super().__init__(message)
        self.status, self.code, self.message, self.operation_id = status, code, message, operation_id
        self.admission = admission

    def payload(self):
        return {"error": {"code": self.code, "message": self.message},
                **({"operation_id": self.operation_id} if self.operation_id else {}),
                **({"admission": self.admission} if self.admission is not None else {})}


def _rejection(native_id, value):
    return validate("DshAdmissionRejection", {"native_id": native_id,
        **{key: value[key] for key in ("operation_id", "runtime_epoch", "capacity_class", "model_revision", "profile_digest")},
        "dispatch_state": "not_dispatched"})


def _associated(native, record, native_id, before_seq):
    return (native.get("native_id") == native_id
        and all(native.get(key) == record[field] for key, field in (
            ("input_operation_id", "operation_id"), ("model_revision", "model_revision"),
            ("input_runtime_epoch", "runtime_epoch"), ("input_profile_digest", "profile_digest"),
            ("capacity_class", "capacity_class")))
        and native.get("input_seq", -1) > before_seq
        and native.get("turn_start_seq", -1) > before_seq
        and native.get("turn_end_seq", -1) > max(native.get("input_seq", -1), native.get("turn_start_seq", -1))
        and native.get("execution") in {"completed", "failed", "interrupted"})


class Admission:
    """Own reserved class slots, native exclusion and conservative recovery."""
    def __init__(self, adapter, *, verify_profile, model_provider=None, image_receipts=None, operations=None, policy=None):
        self.operations = operations or LifecycleOperations()
        self.policy = policy or LifecyclePolicy()
        self.adapter = adapter
        self.verify_profile = verify_profile
        self.runtime_epoch = uuid.uuid4().hex
        self.profile_digest = verify_profile()
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._slots = {"interactive": None, "alert": None}
        self._native = {}
        self._rejected = {kind: 0 for kind in self._slots}
        self._operations = {}
        self._workers = {}  # Thread -> completion of its owned launch attempt.
        self._uncertain = {}
        self._lost = False
        self._stopping = False
        self._switching = False
        self.model_provider = model_provider
        self.image_receipts = image_receipts
        self._management_token = None
        self._management_failure = None
        self._management_workers = set()
        self._management_local = threading.local()
        self._durable_blockers = {}
        self._delivery_failed = False
        with self.operations.scope(self.operations.deadline(6)):
            self._refresh_delivery()

    def _refresh_delivery(self):
        with self.operations.scope(self.operations.deadline(6)):
            return self._read_delivery()

    def _read_delivery(self):
        if self._stopping:
            return  # Admission is closed; stopping cannot invent a failed recovery read.
        # Read outside the state lock, then merge conservative blockers under it.
        # This stage has no child fence with which to release one.
        if self.image_receipts is not None:
            try:
                rows = self.operations.call(self.image_receipts, "recover", self.image_receipts.recover_pending)
                with self._lock:
                    self._durable_blockers = {row["operation_id"]: row for row in rows
                        if self._operations.get(row["operation_id"], {}).get("identity") != {
                            key: row[key] for key in ("operation_id", "native_id", "runtime_epoch", "capacity_class",
                                "child_generation", "model_revision", "profile_digest", "request_digest")}}
            except (sqlite3.Error, OSError, ValueError, DeadlineExpired):
                self._delivery_failed = True

    def _durable_operation(self, native_id, value, digest):
        if self.image_receipts is None:
            return
        try:
            row = self.image_receipts.lookup_operation(value["operation_id"])
        except (sqlite3.Error, OSError, ValueError):
            self._delivery_failed = True
            raise RuntimeErrorResponse(504, "dispatch_uncertain", "Input facts are unavailable", value["operation_id"]) from None
        if row is None:
            return
        if row["legacy"]:
            raise RuntimeErrorResponse(504, "dispatch_uncertain", "Original input identity is unproved", value["operation_id"])
        if (row["native_id"] != native_id or row["request_digest"] != digest
                or any(row[key] != value[key] for key in (
                    "runtime_epoch", "capacity_class", "model_revision", "profile_digest"))):
            raise RuntimeErrorResponse(409, "idempotency_conflict", "Operation ID has different input", value["operation_id"])
        if (row["dispatch_state"] == "not_dispatched" and row["quiesced"] == 1
                and row["outcome"] == "failed" and row["error_code"] in {"runtime_busy", "runtime_unavailable", "input_in_progress"}):
            raise RuntimeErrorResponse({"runtime_busy": 429, "runtime_unavailable": 503, "input_in_progress": 409}[row["error_code"]],
                row["error_code"], "Original input was not dispatched", value["operation_id"],
                admission=_rejection(native_id, value))
        raise RuntimeErrorResponse(504, "dispatch_uncertain", "Original input execution is unproved", value["operation_id"])

    def _capacity_rejection(self, error, native_id, value, digest):
        error.operation_id = value["operation_id"]
        if self.image_receipts is None:
            return error
        try:
            self.image_receipts.mark_not_dispatched(native_id,
                {**value, "request_digest": digest}, error.code)
        except (sqlite3.Error, OSError, ValueError) as exc:
            if not isinstance(exc, ImageDeliveryConflict):
                self._delivery_failed = True
            return RuntimeErrorResponse(504, "dispatch_uncertain", "Input refusal could not be committed", value["operation_id"])
        return RuntimeErrorResponse(error.status, error.code, "Original input was not dispatched",
            value["operation_id"], admission=_rejection(native_id, value))

    @contextmanager
    def management_guard(self, *, deadline=None):
        if deadline is None:
            deadline = self.operations.current_deadline()
        if deadline is None:
            deadline = self.operations.deadline(self.policy.configuration_seconds, reserve=self.policy.cleanup_seconds)
        with self.operations.scope(deadline):
            self._refresh_delivery()
        with self._lock:
            if self._stopping:
                raise RuntimeErrorResponse(503, "runtime_unavailable", "Runtime is stopping")
            if (self._delivery_failed or self._durable_blockers or self._management_failure or self._lost or self._uncertain
                    or self._native or self._management_token is not None):
                raise RuntimeErrorResponse(409, "runtime_busy", "Native runtime is busy")
            token = {"transferred": False, "released": False}
            self._management_token = token
            self._management_local.token = token
        try:
            with self.operations.scope(deadline):
                self.operations.check()
                yield lambda: self._configuration_write_guard(token)
        finally:
            with self._lock:
                self._management_local.token = None
                if not token["transferred"]:
                    self._release_management(token)

    def _release_management(self, token):
        if not token["released"] and self._management_token is token:
            token["released"] = True
            self._management_token = None
            self._changed.notify_all()

    @contextmanager
    def _configuration_write_guard(self, token):
        with self._lock:
            if (getattr(self._management_local, "token", None) is not token
                    or self._management_token is not token or token["released"]
                    or token["transferred"] or token.get("write_started")
                    or self._stopping or self._switching or self._lost
                    or self._delivery_failed or self._durable_blockers or self._uncertain
                    or self._native
                    or any(worker.is_alive() for worker in self._management_workers)):
                raise RuntimeErrorResponse(409, "runtime_busy", "Configuration write requires its management owner")
            token["write_started"] = True
            self._switching = True
        try:
            self.operations.check()
            with self.adapter.configuration_write_guard():
                yield
        finally:
            with self._lock:
                self.runtime_epoch = uuid.uuid4().hex
                self._lost = False
                self._switching = False

    def start_management_task(self, operation):
        with self._lock:
            token = getattr(self._management_local, "token", None)
            if (token is None or self._management_token is not token or token["transferred"]
                    or token.get("write_started")):
                raise RuntimeError("Management task requires the held management guard")
            if self._stopping:
                raise RuntimeErrorResponse(503, "runtime_unavailable", "Runtime is stopping")
            self._management_workers = {worker for worker in self._management_workers if worker.is_alive()}
            deadline = self.operations.deadline(self.policy.verification_seconds)
            token["transferred"] = True
            def run():
                self._management_local.token = token
                try:
                    with self.operations.scope(deadline):
                        self.operations.check()
                        operation()
                except BaseException as error:
                    with self._lock:
                        self._management_failure = error
                        self._lost = True
                finally:
                    with self._lock:
                        self._management_local.token = None
                        self._release_management(token)
            worker = threading.Thread(target=run, name="dsh-model-verification", daemon=True)
            try:
                worker.start()
            except BaseException:
                token["transferred"] = False
                raise
            self._management_workers.add(worker)

    @contextmanager
    def _management_change(self):
        self._refresh_delivery()
        with self._lock:
            token = getattr(self._management_local, "token", None)
            held = token is not None and self._management_token is token and not token["released"]
            if held and token.get("write_started"):
                raise RuntimeErrorResponse(409, "runtime_busy", "Configuration write owns the native lifecycle")
            if self._stopping or self._delivery_failed or self._durable_blockers:
                raise RuntimeErrorResponse(409, "runtime_busy", "Input recovery is unconfirmed")
        if held:
            yield
        else:
            with self.management_guard():
                yield

    def activate(self, revision):
        with self._management_change():
            self._switch_model(revision)

    def deactivate(self):
        with self._management_change():
            self._switch_model()

    def _switch_model(self, revision=None):
        with self._lock:
            self._switching = True
        try:
            if revision is None:
                self.adapter.deactivate()
            else:
                self.adapter.activate(revision)
        finally:
            with self._lock:
                self.runtime_epoch = uuid.uuid4().hex
                self._lost = False
                self._switching = False

    def runtime_state(self):
        return {"active_model_revision": self.adapter.active_model_revision,
                "runtime_epoch": self.runtime_epoch}

    def start(self):
        self._refresh_delivery()
        with self._lock:
            if self._delivery_failed or self._unlocated_recovery():
                raise RuntimeErrorResponse(503, "runtime_unavailable", "Input recovery is unconfirmed")
        self.adapter.start()
        if self.verify_profile() != self.profile_digest:
            self.adapter.close()
            raise RuntimeErrorResponse(409, "profile_mismatch", "Runtime profile changed during startup")

    def close(self, *, deadline=None):
        deadline = deadline or self.operations.cleanup_deadline(self.policy.direct_close_seconds)
        errors = []
        with self.operations.scope(deadline, cleanup=True):
            try:
                self.begin_shutdown()
            except BaseException as error:
                errors.append(error)
            try:
                self.operations.call(self.adapter, "admission-close", self.adapter.close)
            except BaseException as error:
                errors.append(error)
            management_complete = self._join_management(deadline.work_until)
            with self._lock:
                workers = tuple(self._workers.items())
            business_complete = True
            for worker, launched in workers:
                if not launched.wait(deadline.remaining()):
                    business_complete = False
                    continue
                if worker is not threading.current_thread() and worker.ident is not None:
                    worker.join(timeout=deadline.remaining())
                business_complete &= not worker.is_alive()
            settled = self.operations.settle(deadline)
        if errors:
            raise errors[0]
        if not management_complete or not business_complete or not settled:
            return False
        with self._lock:
            return not self._native and not self._durable_blockers and not self._delivery_failed

    def _join_management(self, deadline):
        with self._lock:
            workers = tuple(self._management_workers)
        for worker in workers:
            if worker is not threading.current_thread():
                worker.join(timeout=max(0, deadline - monotonic()))
        with self._lock:
            self._management_workers.difference_update(worker for worker in workers if not worker.is_alive())
            return not self._management_workers

    def begin_shutdown(self):
        # The admission door closes before any external revocation publication.
        self.operations.stop()
        with self._lock:
            self._stopping = True
        with self.operations.scope(self.operations.cleanup_deadline(1), cleanup=True):
            self.adapter.stop_admission()

    def drain(self, timeout_seconds, *, deadline=None):
        budget = deadline or self.operations.deadline(timeout_seconds)
        if budget.remaining() > 0 and not self._stopping:
            with self.operations.scope(budget):
                self._refresh_delivery()
        with self._changed:
            return self._changed.wait_for(lambda: not (self._native or self._management_token
                or self._delivery_failed or self._durable_blockers), timeout=budget.remaining())

    def _unlocated_recovery(self):
        return any(row.get("legacy") or row.get("capacity_class") not in self._slots
                   or not row.get("native_id") for row in self._durable_blockers.values())

    def _release_input(self, record):
        # Only the original record can release its class/native ownership once.
        kind, native_id = record["capacity_class"], record["native_id"]
        if self._slots[kind] is record and self._native.get(native_id) is record:
            self._slots[kind] = None
            del self._native[native_id]
            self._changed.notify_all()

    def snapshot(self):
        self._refresh_delivery()
        with self._lock:
            return {kind: {"occupied": int(self._slots[kind] is not None or any(
                    row.get("capacity_class") == kind for row in self._durable_blockers.values()) or self._unlocated_recovery()),
                "unknown": int(any(row.get("capacity_class") == kind for row in self._durable_blockers.values())
                    or self._unlocated_recovery() or any(row["capacity_class"] == kind
                    and row["native_id"] in self._uncertain for row in self._native.values())),
                "rejected": self._rejected[kind]} for kind in self._slots}

    def _observe_host(self):
        revoke = False
        with self._lock:
            alive = self.adapter.alive
            if not alive and not self._lost and not self._switching:
                # Recovery requires a new service, never only a restarted SDK.
                self.runtime_epoch = uuid.uuid4().hex
                self._lost = True
                revoke = True
            available = alive and not self._lost and not self._stopping and not self._switching
            epoch = self.runtime_epoch
        if revoke:
            with self.operations.scope(self.operations.cleanup_deadline(2), cleanup=True):
                self.adapter.stop_admission()
        return available, epoch

    def web_epoch(self):
        """Observe the current Host lifetime, without computing readiness/profile."""
        available, epoch = self._observe_host()
        if not available:
            raise RuntimeErrorResponse(503, 'runtime_unavailable', 'Native history host is unavailable')
        return epoch

    def health(self):
        self._refresh_delivery()
        available, _ = self._observe_host()
        with self._lock:
            ready = available and not self._delivery_failed and not self._unlocated_recovery()
        try:
            ready = ready and self.verify_profile() == self.profile_digest
            if self.model_provider is not None:
                ready = ready and self.model_provider.provider_for_new_job().revision == self.adapter.active_model_revision
        except (ValueError, OSError):
            ready = False
        return validate("DshRuntimeHealth", {"ready": ready, "runtime_epoch": self.runtime_epoch,
                                             "profile_digest": self.profile_digest,
                                             "tool_proxy": self.adapter.tool_proxy_state})

    def _ready(self):
        if not self.health()["ready"]:
            raise RuntimeErrorResponse(503, "runtime_unavailable", "Native runtime is unavailable")

    def submit(self, native_id, value, *, tool_grant=None):
        self._refresh_delivery()
        try:
            request = validate_input(value, tool_grant=deepcopy(tool_grant))
        except InputPreparationError as exc:
            raise RuntimeErrorResponse(exc.status, exc.code, exc.message) from exc
        value, tool_grant, planning = request.value, request.tool_grant, request.planning
        unavailable = None
        try:
            self._ready()
        except RuntimeErrorResponse as exc:
            unavailable = exc
        operation_id = value["operation_id"]
        digest = request.digest(native_id)
        with self._lock:
            if self._delivery_failed:
                raise RuntimeErrorResponse(504, "dispatch_uncertain", "Input recovery is unavailable", operation_id)
            existing = self._operations.get(operation_id)
            if existing:
                if existing["digest"] != digest:
                    raise RuntimeErrorResponse(409, "idempotency_conflict", "Operation ID has different input", operation_id)
                if existing["state"] == "accepted":
                    return 200, existing["receipt"]
                error = existing.get("error") or RuntimeErrorResponse(504, "dispatch_uncertain", "Admission is uncertain", operation_id)
                raise error
            self._durable_operation(native_id, value, digest)
            rejection = unavailable
            if value["runtime_epoch"] != self.runtime_epoch:
                rejection = RuntimeErrorResponse(409, "stale_cursor", "Runtime epoch changed")
            elif value["profile_digest"] != self.profile_digest:
                rejection = RuntimeErrorResponse(409, "profile_mismatch", "Runtime profile mismatch")
            elif any(row["native_id"] == native_id for row in self._durable_blockers.values()):
                rejection = RuntimeErrorResponse(409, "input_in_progress", "Original input is unconfirmed")
            elif native_id in self._native:
                rejection = RuntimeErrorResponse(409, "input_in_progress", "Native input still owns execution")
            elif self._stopping:
                rejection = RuntimeErrorResponse(503, "runtime_unavailable", "Native capacity is unavailable")
            elif self._unlocated_recovery() or self._management_token is not None or self._switching:
                rejection = RuntimeErrorResponse(429, "runtime_busy", "Management or recovery holds capacity")
            elif self._slots[value["capacity_class"]] is not None or any(
                    row.get("capacity_class") == value["capacity_class"] for row in self._durable_blockers.values()):
                rejection = RuntimeErrorResponse(429, "runtime_busy", "Reserved class is occupied")
            if rejection is not None:
                self._rejected[value["capacity_class"]] += 1
                rejection.operation_id = operation_id
                if rejection.code in {"runtime_busy", "runtime_unavailable", "input_in_progress"}:
                    rejection = self._capacity_rejection(rejection, native_id, value, digest)
                self._operations[operation_id] = {"digest": digest, "state": "rejected", "error": rejection}
                raise rejection
            # Reserve before the first SDK side effect. This entry is never retried.
            record = {"digest": digest, "state": "reserved", "native_id": native_id,
                      **{key: value[key] for key in ("operation_id", "model_revision", "runtime_epoch", "profile_digest", "capacity_class")}}
            record["settle_lock"] = threading.Lock()
            if planning:
                record.update(purpose="change_plan", operation_id=operation_id, native_id=native_id,
                    **{key: value[key] for key in ("model_revision", "runtime_epoch", "profile_digest", "input_digest")})
            self._operations[operation_id] = record
            self._slots[value["capacity_class"]] = self._native[native_id] = record
        attempted = False
        dispatch_unacknowledged = False
        prior_unknown = False
        reserved = preparing = committed = False
        state = {"last_seq": -1}
        try:
            # Configuration can change between the optimistic health read and
            # slot acquisition. Freeze only after owning the same management slot.
            self._ready()
            if value["runtime_epoch"] != self.runtime_epoch:
                raise RuntimeErrorResponse(409, "stale_cursor", "Runtime epoch changed")
            if self.model_provider is not None:
                provider = self.model_provider.provider_for_new_job()
                revision = provider.revision
                if revision != value.get("model_revision") or revision != self.adapter.active_model_revision:
                    raise RuntimeErrorResponse(409, "model_revision_mismatch", "Model revision changed")
            state = self.query(native_id, **({"kind": PLANNING_QUERY_KIND} if planning else {}))
            if self.image_receipts is not None:
                previous_delivery = self.image_receipts.project(native_id, {**state, "image_count": state.get("image_count", 0)})
                if self.image_receipts.unresolved(native_id) or (previous_delivery is not None
                        and previous_delivery["state"] not in {"complete", "failed"}):
                    prior_unknown = True
                    raise RuntimeErrorResponse(409, "input_in_progress", "Previous image delivery is unconfirmed")
                if previous_delivery is not None and state.get("input_profile_digest") != self.profile_digest:
                    raise RuntimeErrorResponse(409, "profile_mismatch", "Native session belongs to another profile")
            try:
                prepared = prepare_native_input(request, native_id, state, runtime_epoch=self.runtime_epoch,
                    image_input_supported=self.model_provider is not None and getattr(provider, "image_input_supported", False))
            except InputPreparationError as exc:
                raise RuntimeErrorResponse(exc.status, exc.code, exc.message) from exc
            prompt, images, required_images, last_seq = prepared.prompt, prepared.images, prepared.required_images, prepared.before_seq
            record.update(requires_images=bool(required_images))
            self.adapter.query(native_id, kind="preflight")
            if self.image_receipts is None:
                raise RuntimeErrorResponse(503, "runtime_unavailable", "Durable input ownership is unavailable")
            identity = {key: record[key] for key in ("operation_id", "native_id", "runtime_epoch",
                "capacity_class", "model_revision", "profile_digest")}
            identity.update(child_generation=uuid.uuid4().hex, request_digest=digest)
            record.update(identity=identity, before_seq=last_seq)
            reserved = True  # A failed commit observation is uncertain, never a retry permit.
            if self.model_provider is not None:
                self.model_provider.reserve_input(self.image_receipts, identity, last_seq, required_images)
            else:
                self.image_receipts.reserve(native_id, identity, last_seq, required_images)
            committed = True
            preparing = True
            self.adapter.prepare_input(identity)
            with self._lock:
                # Recheck the lifecycle state while holding the same lock as
                # shutdown, loss recovery, and epoch changes.  No tool gate
                # binding is allowed after the optimistic admission checks.
                if self._stopping or self._lost or self._switching:
                    raise RuntimeErrorResponse(503, "runtime_unavailable", "Native runtime is unavailable")
                if value["runtime_epoch"] != self.runtime_epoch:
                    raise RuntimeErrorResponse(409, "stale_cursor", "Runtime epoch changed")
            self.adapter.bind_input(identity, tool_grant)
            with self._lock:
                if self._stopping or self._lost or self._switching:
                    raise RuntimeErrorResponse(503, "runtime_unavailable", "Native runtime is unavailable")
                if value["runtime_epoch"] != self.runtime_epoch:
                    raise RuntimeErrorResponse(409, "stale_cursor", "Runtime epoch changed")
            attempted = True
            self.image_receipts.mark_attempting(identity)
            dispatch_unacknowledged = True  # Only after the durable attempt committed.
            record['execution_deadline'] = Deadline.after(920, reserve=20, clock=self.operations.clock)
            message_id = self.adapter.dispatch(native_id, prompt, action=value["action"],
                execution_deadline=record['execution_deadline'],
                **({"request_id": value["client_request_id"]} if "client_request_id" in value else {}), **(
                {"images": images, "required_images": required_images} if required_images else {}))
            dispatch_unacknowledged = False  # ACK persistence failure is not an ACK loss.
            self.image_receipts.mark_accepted(identity)
            receipt = validate("DshRuntimeReceipt", {"operation_id": operation_id, "native_id": native_id,
                                                    "runtime_epoch": value["runtime_epoch"], "accepted": True,
                                                    "capacity_class": value["capacity_class"],
                                                    "model_revision": value["model_revision"],
                                                    **({"message_id": message_id} if "client_request_id" in value else {})})
            with self._lock:
                record.update(state="accepted", receipt=receipt)
            self._start_wait(record)
            return 202, receipt
        except Exception as exc:
            safe = not attempted and not prior_unknown and (not reserved or committed)
            if safe and reserved:
                try:
                    if preparing and self.adapter.retire_input(identity) is not True:
                        raise RuntimeError("Input cleanup is unproved")
                    self.image_receipts.mark_not_dispatched(native_id, identity, "runtime_unavailable", fenced=True)
                except Exception:  # noqa: BLE001 - any cleanup or commit failure retains ownership
                    safe = False
            if not safe and preparing:
                try:
                    self.adapter.stop_input(identity)
                except Exception:  # noqa: BLE001 - revocation failure retains the original E
                    logging.getLogger(__name__).warning("Tool revocation is unconfirmed; input remains owned")
            with self._lock:
                if not safe:
                    self._uncertain[native_id] = {"operation_id": operation_id, "before_seq": state.get("last_seq", -1)}
                    record["state"] = "uncertain"
                    error = RuntimeErrorResponse(504, "dispatch_uncertain", "Native admission could not be confirmed", operation_id)
                else:
                    record["state"] = "rejected"
                    error = exc if isinstance(exc, RuntimeErrorResponse) else RuntimeErrorResponse(
                        503, "runtime_unavailable", "Native admission failed", operation_id)
                    error.operation_id = operation_id
                    if reserved:
                        error = RuntimeErrorResponse(503, "runtime_unavailable", "Native input was not dispatched",
                            operation_id, admission=_rejection(native_id, value))
                    elif error.code in {"runtime_busy", "runtime_unavailable"}:
                        error = self._capacity_rejection(error, native_id, value, digest)
                    self._release_input(record)
                record["error"] = error
            if dispatch_unacknowledged:
                try:
                    self._start_wait(record)
                except Exception:  # noqa: BLE001 - launch failure keeps the original 504/owner
                    logging.getLogger(__name__).warning("Input observer launch is unconfirmed")
            raise error from exc

    def _start_wait(self, record):
        launched = threading.Event()
        permitted = False

        def run():
            # A launcher can block or raise after starting the actual thread.
            # Until its outcome is known, close owns this whole launch attempt.
            launched.wait()
            try:
                with self._lock:
                    observe = permitted and not self._stopping
                    if not observe:
                        self._uncertain[record["native_id"]] = {
                            "operation_id": record["operation_id"], "before_seq": record["before_seq"]}
                if observe:
                    self._wait(record["native_id"], record["operation_id"])
            finally:
                with self._lock:
                    self._workers.pop(worker, None)
                    self._changed.notify_all()

        worker = threading.Thread(target=run, daemon=False,
                                  name="dsh-native-wait-" + record["capacity_class"])
        with self._lock:
            if self._stopping:
                raise RuntimeError("Runtime is stopping; input remains owned")
            self._workers[worker] = launched
        try:
            worker.start()
            permitted = True
        except BaseException:
            with self._lock:
                if worker.ident is None:
                    self._workers.pop(worker, None)
            raise
        finally:
            launched.set()

    def _settle(self, record, native):
        identity = record["identity"]
        with record["settle_lock"]:
            if record.get("quiesced"):
                return
            proves = proves_terminal if record.get("purpose") == "change_plan" else _associated
            if not proves(native, record, record["native_id"], record["before_seq"]):
                raise RuntimeError("Native terminal does not prove this input")
            self.adapter.stop_input(identity)
            parent = self.adapter.parent_result(identity)
            budget_stop = native.get('stop_reason') in {'turn_budget_exhausted', 'step_budget_exhausted',
                'budget_exhausted', 'session_budget_exhausted', 'grant_expired'}
            if (not isinstance(parent, dict) or parent.get("identity") != identity
                    or type(parent.get("admitted")) is not int
                    or parent['admitted'] < (0 if budget_stop and parent.get('admission_closed') is True else 1)
                    or parent.get("pending") != 0 or parent.get("settled") != parent["admitted"]):
                raise RuntimeError("This input's parent barrier is incomplete")
            complete = native["execution"] == "completed" and parent.get("failed") == 0
            delivery = {"state": "complete" if complete else "failed", "error_code": None if complete else "provider_unavailable"}
            if not complete:
                delivery['error_code'] = (native.get('stop_reason') if budget_stop else
                    'model_request_timeout' if parent.get('reason_code') == 'timeout' else
                    native.get('stop_reason') or 'provider_unavailable')
            if record.get("requires_images"):
                delivery = self.adapter.image_delivery(identity) or {"state": "unknown", "error_code": None}
                if native.get("image_offloaded") or not complete and delivery["state"] == "complete":
                    delivery = {"state": "unknown", "error_code": "image_delivery_incomplete"}
                if delivery['state'] == 'failed' and budget_stop:
                    delivery['error_code'] = native['stop_reason']
            if delivery["state"] == "unknown" or native["execution"] == "completed" and not complete:
                raise RuntimeError("Input delivery is incomplete")
            if not record.get("frozen"):
                self.image_receipts.freeze(record["native_id"], record["operation_id"],
                    {**native, "image_count": native.get("image_count", 0)}, delivery, identity=identity, parent=parent)
                record.update(frozen=True, image_delivery=delivery, delivery_seq=native["turn_end_seq"])
            if self.model_provider is not None:
                self.model_provider.record_input_result(self.image_receipts, identity)
            if self.adapter.retire_input(identity) is not True:
                raise RuntimeError("Local execution cleanup is unproved")
            self.image_receipts.mark_quiesced(identity, fenced=True)
            with self._lock:
                record["quiesced"] = True
                self._uncertain.pop(record["native_id"], None)
                self._release_input(record)

    def _wait(self, native_id, operation_id):
        record = self._operations[operation_id]
        root = record['execution_deadline']
        cleanup = None
        try:
            self.adapter.wait(native_id)
            # Shutdown closes new effects, not proof/retirement of an accepted E.
            cleanup = root.cleanup().limited_by(self.policy.cleanup_seconds)
            with self.operations.scope(cleanup, cleanup=True):
                self._settle(record, self.adapter.query(native_id, **(
                    {"kind": PLANNING_QUERY_KIND} if record.get("purpose") == "change_plan" else {})))
        except Exception:  # noqa: BLE001 - terminal or cleanup uncertainty must retain the exact input
            try:
                with self.operations.scope(cleanup or root.cleanup().limited_by(self.policy.cleanup_seconds), cleanup=True):
                    self.adapter.stop_input(record["identity"])
            except Exception:  # noqa: BLE001 - revocation failure retains the original E
                logging.getLogger(__name__).warning("Tool revocation is unconfirmed; input remains owned")
            with self._lock:
                self._uncertain[native_id] = {"operation_id": operation_id, "before_seq": record["before_seq"]}

    def query(self, native_id, **query):
        self._refresh_delivery()
        if self._stopping or self._switching or self._lost or not self.adapter.alive:
            raise RuntimeErrorResponse(503, "runtime_unavailable", "Native history host is unavailable")
        with self._lock:
            pending = self._uncertain.get(native_id)
            pending_record = self._operations.get(pending["operation_id"], {}) if pending else {}
        if pending_record.get("purpose") == "change_plan" and query.get("kind") != PLANNING_QUERY_KIND:
            self.query(native_id, kind=PLANNING_QUERY_KIND)
        try:
            result = self.adapter.query(native_id, **query)
        except NativeHistoryError as exc:
            if exc.code == "not_found" and query.get("kind", "view") in {"view", PLANNING_QUERY_KIND}:
                result = (empty_projection(native_id) if query.get("kind") == PLANNING_QUERY_KIND else
                          {"native_id": native_id, "execution": "not_started", "last_seq": -1})
            else:
                status = 400 if exc.code == "invalid_request" else 503
                raise RuntimeErrorResponse(status, exc.code, "Native history is unavailable") from exc
        if self.image_receipts is not None:
            if query.get("kind", "view") in {"view", PLANNING_QUERY_KIND} and result["execution"] in {"completed", "failed", "interrupted"}:
                proof = self.image_receipts.project(native_id, {**result, "image_count": result.get("image_count", 0)})
                if proof is not None and proof["state"] not in {"complete", "failed"}:
                    result["execution"] = "unknown"
                    result.pop("result", None)
                    if query.get("kind") == PLANNING_QUERY_KIND:
                        result["output"] = None
            elif query.get("kind") == "history":
                proved = [turn for turn in result.get("turn_proofs", []) if (
                    self.image_receipts.project(native_id, {**turn, "image_count": turn.get("image_count", 0)}) or {}
                    ).get("state", "complete") == "complete"]
                allowed = {turn["input_operation_id"] for turn in proved}
                result["turn_proofs"] = proved
                for event in result["events"]:
                    if event["type"] == "answer" and event["display"].get("input_id") not in allowed:
                        event.update(type="status", display={key: val for key, val in event["display"].items() if key != "text"})
        with self._lock:
            # Native terminal alone cannot release recovered durable ownership.
            blockers = [row for row in self._durable_blockers.values() if row["native_id"] == native_id]
            if self._delivery_failed or blockers:
                if query.get("kind", "view") in {"view", PLANNING_QUERY_KIND}:
                    result["execution"] = "unknown"
                    result.pop("result", None)
                    if query.get("kind") == PLANNING_QUERY_KIND:
                        result["output"] = None
                elif query.get("kind") == "history":
                    blocked_ops = {row["operation_id"] for row in blockers}
                    for event in result["events"]:
                        if event["type"] == "answer" and (self._delivery_failed
                                or event["display"].get("input_id") in blocked_ops):
                            event.update(type="status", display={
                                **{key: val for key, val in event["display"].items() if key != "text"},
                                "summary": "Input delivery is unconfirmed; no analysis answer available"})
                    result["turn_proofs"] = [turn for turn in result.get("turn_proofs", [])
                        if not self._delivery_failed and turn.get("input_operation_id") not in blocked_ops]
                return result
            pending = self._uncertain.get(native_id)
            pending_record = self._operations.get(pending["operation_id"], {}) if pending else {}
        if pending:
            # Reads never prompt, replay, or infer quiescence from a native terminal.
            # Settlement is owned by the input worker; incomplete facts stay owned.
            result["execution"] = "unknown"
            result.pop("result", None)
            if query.get("kind") == PLANNING_QUERY_KIND:
                result["output"] = None
        return result

    def image_delivery_for(self, native):
        """Return only the in-memory image facts needed by the view projection."""
        record = self._operations.get(native.get("input_operation_id"), {})
        delivery = (record.get("image_delivery")
                    if record.get("delivery_seq") == native.get("turn_end_seq") else None)
        return bool(record.get("requires_images")), delivery
