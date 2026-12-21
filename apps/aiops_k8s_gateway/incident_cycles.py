"""Incident-owned observation of the current lifecycle cycle.

This reader shares no recovery mutation or Evidence dependencies. Migrated
history retains its unknown cycle; readers cannot infer or advance one.
"""
from __future__ import annotations

import sqlite3


def read_cycle_in(conn: sqlite3.Connection, incident_id: str) -> int | None:
    """Read the observed lifecycle cycle; migrated history has no inferred cycle."""
    row = conn.execute("SELECT cycle_id FROM incidents WHERE id=?", (incident_id,)).fetchone()
    return row[0] if row is not None else None
