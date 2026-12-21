"""Durable parent-barrier facts; native storage remains the only history owner."""
from __future__ import annotations

from .model_provider_repository import connect
from aiops.contracts.dsh_model_provider import bounded_reason_code


class ImageDeliveryConflict(ValueError):
    pass


_BLOCKING = "(outcome IN ('pending','unknown') OR quiesced=0)"
_IDENTITY = ("operation_id", "native_id", "runtime_epoch", "capacity_class", "child_generation",
             "model_revision", "profile_digest", "request_digest")
_BUDGET_CODES = {'turn_budget_exhausted', 'step_budget_exhausted',
                 'budget_exhausted', 'session_budget_exhausted', 'grant_expired'}


def _budget_failure(row):
    return (not row['legacy'] and row['outcome'] == 'failed'
            and row['error_code'] in _BUDGET_CODES and row['provider_reason_code'] is None)


class ImageDeliveryReceipts:
    """One fact owner for all inputs; the historical public class name is retained.

    Admission consumes durable refusals and conservative recovery blockers.
    Positive control-plane execution still awaits its lifecycle/fence cutover.
    Missing control identity is accepted only by the existing image entry point,
    and is permanently legacy. No identity is reconstructed from model output.
    """

    def __init__(self, db_path, *, operations=None):
        self.db_path = db_path
        self.operations = operations

    def reserve(self, native_id, value, before_seq, image_count, *, provider=None):
        record = self._record(native_id, value, before_seq, image_count)
        transaction = connect(self.db_path) if provider is None else provider.delivery_transaction(self.db_path)
        with transaction as conn:
            if provider is None:
                conn.execute("BEGIN IMMEDIATE")
            else:
                if record["legacy"]:
                    raise ImageDeliveryConflict("invalid_delivery_identity")
                record.update(provider_admission_seq=provider.allocate_admission(conn, record["model_revision"]),
                              provider_applied=0)
            if conn.execute("SELECT 1 FROM runtime_input_delivery WHERE operation_id=?", (value["operation_id"],)).fetchone():
                raise ImageDeliveryConflict("idempotency_conflict")
            if conn.execute(f"SELECT 1 FROM runtime_input_delivery WHERE native_id=? AND {_BLOCKING}",
                            (native_id,)).fetchone():
                raise ImageDeliveryConflict("input_in_progress")
            self._insert(conn, record)

    def frozen_observation(self, identity, *, transaction):
        """Read exact durable aggregate proof in the Provider application transaction."""
        row = self._owned(transaction, identity)
        if (row["provider_admission_seq"] is None or row["provider_applied"] is None
                or row["outcome"] not in {"complete", "failed"}
                or row["dispatch_state"] not in {"attempting", "accepted"}
                or row["parent_admitted"] is None or row["parent_admitted"] < (0 if _budget_failure(row) else 1)
                or row["parent_settled"] != row["parent_admitted"]
                or row["parent_failed"] is None
                or not 0 <= row["parent_failed"] <= row["parent_settled"]
                or not _budget_failure(row) and (row["parent_failed"] == 0) != (row["provider_reason_code"] is None)):
            raise ImageDeliveryConflict("parent_incomplete")
        return dict(row)

    def mark_provider_applied(self, identity, *, transaction):
        """Called only after Provider application, on the shared owner transaction."""
        row = self.frozen_observation(identity, transaction=transaction)
        transaction.execute("UPDATE runtime_input_delivery SET provider_applied=1 WHERE operation_id=?",
                            (row["operation_id"],))

    def mark_attempting(self, identity):
        """Commit immediately before the one prompt call; never downgrade this fact."""
        self._transition(identity, "reserved", "attempting")

    def mark_accepted(self, identity):
        """An ACK is dispatch evidence, never terminal or release evidence."""
        self._transition(identity, "attempting", "accepted")

    def get(self, identity):
        """Read frozen dispatch facts for exact idempotency/recovery decisions."""
        with connect(self.db_path) as conn:
            return dict(self._owned(conn, identity))

    def lookup_operation(self, operation_id):
        """Read the globally unique original fact without inventing its identity.

        Absence is distinct from database failure. Callers must still compare
        the frozen request and let the final write transaction check ownership.
        """
        if not isinstance(operation_id, str) or not operation_id:
            raise ImageDeliveryConflict("invalid_delivery_identity")
        with connect(self.db_path) as conn:
            row = conn.execute("SELECT * FROM runtime_input_delivery WHERE operation_id=?",
                               (operation_id,)).fetchone()
        return dict(row) if row is not None else None

    def _transition(self, identity, previous, target):
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._owned(conn, identity)
            if row["outcome"] != "pending" or row["dispatch_state"] not in {previous, target}:
                raise ImageDeliveryConflict("invalid_dispatch_transition")
            conn.execute("UPDATE runtime_input_delivery SET dispatch_state=? WHERE operation_id=?",
                         (target, row["operation_id"]))

    def mark_not_dispatched(self, native_id, value, error_code, *, fenced=False):
        """Record a checked refusal, or fenced cleanup of a pre-attempt reservation.

        The caller owns the no-prompt/fence observation. An attempting record can
        never use this path, even when native history contains no input.
        """
        record = self._record(native_id, value, None, 0, refusal=True)
        if not isinstance(error_code, str) or not error_code:
            raise ImageDeliveryConflict("invalid_refusal")
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM runtime_input_delivery WHERE operation_id=?",
                               (value["operation_id"],)).fetchone()
            if row is not None:
                self._check_owner(row, record)
                if row["dispatch_state"] == "not_dispatched" and row["error_code"] == error_code:
                    return
                if row["dispatch_state"] != "reserved" or row["outcome"] != "pending" or fenced is not True:
                    raise ImageDeliveryConflict("dispatch_may_have_started")
                conn.execute("UPDATE runtime_input_delivery SET dispatch_state='not_dispatched',outcome='failed',"
                             "error_code=?,quiesced=1 WHERE operation_id=?", (error_code, value["operation_id"]))
            else:
                record.update(dispatch_state="not_dispatched", outcome="failed", quiesced=1, error_code=error_code)
                self._insert(conn, record)

    def freeze(self, native_id, operation_id, native, delivery, *, identity=None, parent=None):
        """Persist exact terminal and parent proof, without inferring child exit."""
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM runtime_input_delivery WHERE operation_id=?", (operation_id,)).fetchone()
            if row is None or not self._identity(row, native_id, native, terminal=False):
                raise ImageDeliveryConflict("image_delivery_incomplete")
            if row["outcome"] != "pending" and not (not row["legacy"] and row["outcome"] == "unknown"):
                raise ImageDeliveryConflict("image_delivery_incomplete")
            if row["outcome"] == "unknown" and not self._identity(row, native_id, native):
                raise ImageDeliveryConflict("image_delivery_incomplete")
            if delivery["state"] not in {"complete", "failed", "unknown"}:
                raise ImageDeliveryConflict("image_delivery_incomplete")
            if delivery["state"] == "complete" and (native["execution"] != "completed" or delivery["error_code"] is not None):
                raise ImageDeliveryConflict("image_delivery_incomplete")
            admitted = settled = failed = reason = None
            if not row["legacy"]:
                self._check_owner(row, identity)
                if delivery["state"] == "complete" and native.get("image_offloaded"):
                    raise ImageDeliveryConflict("image_delivery_incomplete")
                if row["dispatch_state"] not in {"attempting", "accepted"}:
                    raise ImageDeliveryConflict("dispatch_not_attempted")
                if delivery["state"] == "failed" and native["execution"] not in {"failed", "interrupted"}:
                    raise ImageDeliveryConflict("terminal_mismatch")
                if delivery["state"] != "unknown":
                    if not isinstance(parent, dict):
                        raise ImageDeliveryConflict("parent_incomplete")
                    self._check_owner(row, parent.get("identity"))
                    admitted, settled, failed = (parent.get(k) for k in ("admitted", "settled", "failed"))
                    pending = parent.get("pending")
                    budget = (delivery['state'] == 'failed' and delivery['error_code'] in _BUDGET_CODES
                        and native.get('stop_reason') == delivery['error_code']
                        and parent.get('admission_closed') is True)
                    if (any(type(n) is not int for n in (admitted, settled, failed, pending))
                            or admitted < (0 if budget else 1) or settled != admitted or pending != 0 or not 0 <= failed <= settled
                            or (delivery["state"] == "complete" and failed != 0)):
                        raise ImageDeliveryConflict("parent_incomplete")
                    if row["provider_admission_seq"] is not None:
                        reason = parent.get("reason_code")
                        if ("reason_code" not in parent
                                or ((failed == 0) != (reason is None) and not
                                    (budget and type(parent.get('local_cancelled')) is int
                                     and parent['local_cancelled'] == failed and reason is None))
                                or (reason is not None and (not isinstance(reason, str)
                                    or bounded_reason_code(reason) != reason))):
                            raise ImageDeliveryConflict("parent_incomplete")
            elif row["dispatch_state"] != "reserved":
                raise ImageDeliveryConflict("image_delivery_incomplete")
            conn.execute("""UPDATE runtime_input_delivery SET outcome=?,error_code=?,input_seq=?,turn_start_seq=?,
                turn_end_seq=?,parent_admitted=?,parent_settled=?,parent_failed=?,provider_reason_code=?,
                quiesced=? WHERE operation_id=?""",
                (delivery["state"], delivery["error_code"], native["input_seq"], native["turn_start_seq"],
                 native["turn_end_seq"], admitted, settled, failed, reason,
                 int(bool(row["legacy"]) and delivery["state"] != "unknown"), operation_id))

    def mark_quiesced(self, identity, *, fenced):
        """Apply an exact child/worker fence observation after durable settlement."""
        with connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._owned(conn, identity)
            if (fenced is not True or row["outcome"] not in {"complete", "failed"}
                    or (row["provider_admission_seq"] is not None and row["provider_applied"] != 1)):
                raise ImageDeliveryConflict("execution_not_quiesced")
            conn.execute("UPDATE runtime_input_delivery SET quiesced=1 WHERE operation_id=?", (row["operation_id"],))

    def recover_pending(self):
        """Read-only conservative blockers, across epochs; legacy means global.

        This reports facts, not scheduler slots. It neither acquires an owner
        fence nor claims old writers exited. C2 must enforce these prerequisites.
        """
        with connect(self.db_path, operations=self.operations) as conn:
            rows = conn.execute(f"SELECT * FROM runtime_input_delivery WHERE {_BLOCKING} ORDER BY operation_id").fetchall()
        return [{**dict(row), "persisted_outcome": row["outcome"], "outcome": "unknown"} for row in rows]

    def project(self, native_id, native):
        """Match an individual native turn, never the session's latest success."""
        with connect(self.db_path) as conn:
            row = conn.execute("SELECT * FROM runtime_input_delivery WHERE operation_id=?",
                               (native.get("input_operation_id"),)).fetchone()
            prior_image = conn.execute("SELECT 1 FROM runtime_input_delivery WHERE native_id=? AND before_seq<? LIMIT 1",
                                       (native_id, native.get("input_seq", -1))).fetchone()
        if row is None and not native.get("image_count", 0) and prior_image is None:
            return None
        unknown = {"state": "pending" if native.get("execution") == "running" else "unknown", "error_code": None,
                   "runtime_epoch": native.get("input_runtime_epoch")}
        if row is None or not self._identity(row, native_id, native):
            return unknown
        if not row["legacy"] and not row["quiesced"]:
            return unknown
        if row["outcome"] == "complete" and (native["execution"] != "completed" or native.get("image_offloaded")):
            return unknown
        return {"state": row["outcome"] if row["outcome"] != "pending" else "unknown",
                "error_code": row["error_code"], "runtime_epoch": row["runtime_epoch"]}

    def unresolved(self, native_id):
        with connect(self.db_path) as conn:
            return conn.execute(f"SELECT 1 FROM runtime_input_delivery WHERE native_id=? AND {_BLOCKING}",
                                (native_id,)).fetchone() is not None

    def pending_after(self, native_id, last_seq):
        """A newer reserved dispatch cannot expose the preceding turn as its answer."""
        with connect(self.db_path) as conn:
            return conn.execute(f"SELECT 1 FROM runtime_input_delivery WHERE native_id=? AND {_BLOCKING} "
                                "AND before_seq>=?", (native_id, last_seq)).fetchone() is not None

    @staticmethod
    def _record(native_id, value, before_seq, image_count, *, refusal=False):
        control = {"capacity_class", "child_generation", "request_digest"}
        modern = refusal or bool(control.intersection(value))
        if (not isinstance(native_id, str) or not native_id
                or any(not isinstance(value.get(k), str) or not value[k]
                       for k in ("operation_id", "runtime_epoch", "model_revision", "profile_digest"))
                or type(image_count) is not int or image_count < (0 if modern else 1)
                or (not refusal and (type(before_seq) is not int or before_seq < -1))):
            raise ImageDeliveryConflict("invalid_delivery_identity")
        record = {k: value[k] for k in ("operation_id", "runtime_epoch", "model_revision", "profile_digest")}
        record.update(native_id=native_id, before_seq=before_seq, image_count=image_count, legacy=int(not modern),
                      dispatch_state="reserved", outcome="pending", quiesced=0,
                      capacity_class=None, child_generation=None, request_digest=None)
        if modern:
            digest = value.get("request_digest")
            generation = value.get("child_generation")
            if (value.get("capacity_class") not in {"interactive", "alert"}
                    or not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)
                    or (not refusal and (not isinstance(generation, str) or not generation))
                    or (generation is not None and (not isinstance(generation, str) or not generation))):
                raise ImageDeliveryConflict("invalid_delivery_identity")
            record.update(capacity_class=value["capacity_class"], request_digest=digest, child_generation=generation)
        return record

    @staticmethod
    def _insert(conn, record):
        columns = ",".join(record)
        placeholders = ",".join("?" for _ in record)
        conn.execute(f"INSERT INTO runtime_input_delivery ({columns}) VALUES ({placeholders})", tuple(record.values()))

    @staticmethod
    def _check_owner(row, identity):
        if row["legacy"] or not isinstance(identity, dict) or any(row[k] != identity.get(k) for k in _IDENTITY):
            raise ImageDeliveryConflict("idempotency_conflict")

    def _owned(self, conn, identity):
        if not isinstance(identity, dict):
            raise ImageDeliveryConflict("invalid_delivery_identity")
        row = conn.execute("SELECT * FROM runtime_input_delivery WHERE operation_id=?",
                           (identity.get("operation_id"),)).fetchone()
        if row is None:
            raise ImageDeliveryConflict("unknown_operation")
        self._check_owner(row, identity)
        return row

    @staticmethod
    def _identity(row, native_id, native, *, terminal=True):
        seqs = [native.get(key, -1) for key in ("input_seq", "turn_start_seq", "turn_end_seq")]
        return (row["native_id"] == native_id == native.get("native_id")
                and row["operation_id"] == native.get("input_operation_id")
                and row["model_revision"] == native.get("model_revision")
                and row["profile_digest"] == native.get("input_profile_digest")
                and row["runtime_epoch"] == native.get("input_runtime_epoch")
                and row["image_count"] == native.get("image_count")
                and row["before_seq"] is not None
                and all(type(seq) is int and seq >= 0 for seq in seqs)
                and min(seqs[:2]) > row["before_seq"] and seqs[2] > max(seqs[:2])
                and native.get("execution") in {"completed", "failed", "interrupted"}
                and (not terminal or seqs == [row[key] for key in ("input_seq", "turn_start_seq", "turn_end_seq")]))
