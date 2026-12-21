"""Gateway producer admission against code-owned, immutable interpreters."""

from aiops.contracts.dsh import canonical_json

from .dsh_investigation_producers import ProducerVersionError, known_descriptor


def _checked(row):
    if row is None:
        raise ProducerVersionError("producer_version_unknown")
    descriptor = known_descriptor(row["digest"])
    if row["descriptor_json"] != canonical_json(descriptor).decode():
        raise ProducerVersionError("producer_descriptor_mismatch")
    return descriptor


def _require_registry(conn):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_producer_versions'").fetchone() is None:
        raise ProducerVersionError("producer_version_unknown")


def active_in(conn):
    """Select the sole active version before reserving an ordinary input."""
    _require_registry(conn)
    rows = conn.execute("SELECT * FROM dsh_producer_versions WHERE state='active'").fetchall()
    if len(rows) != 1:
        raise ProducerVersionError("producer_version_unknown")
    row = rows[0]
    return row["digest"], _checked(row)


def require_receipt_in(conn, receipt, purpose):
    """Resolve the receipt's own interpreter; draining keeps existing inputs."""
    if purpose not in {"parse", "publish", "tool", "dispatch"}:
        raise ValueError("Invalid producer purpose")
    digest = receipt["producer_digest"]
    descriptor = known_descriptor(digest)
    _require_registry(conn)
    row = conn.execute("SELECT * FROM dsh_producer_versions WHERE digest=?", (digest,)).fetchone()
    _checked(row)
    if row["state"] not in {"active", "draining"}:
        raise ProducerVersionError("producer_version_retired")
    if (receipt["expected_result_schema"] != descriptor["expected_result_schema"]
            or receipt["evidence_generation"] != descriptor["evidence_generation"]):
        raise ProducerVersionError("producer_descriptor_mismatch")
    return descriptor
