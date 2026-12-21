"""Persisted image-delivery boundaries required for native content reads."""
from __future__ import annotations

import sqlite3


def withheld_sequences_in(conn: sqlite3.Connection, chat_id: str) -> list[int] | None:
    """Read exact withheld boundaries, or refuse the entire Chat when unknown.

    The caller owns authorization and the read transaction. Only committed
    receipt facts are consulted here; this never reconciles delivery proofs.
    An empty list permits an unfiltered read; None must refuse the whole read.
    """
    withheld = conn.execute("SELECT image_delivery_seq FROM dsh_chat_inputs WHERE chat_id=? "
        "AND image_delivery_state IS NOT NULL AND image_delivery_state!='complete'", (chat_id,)).fetchall()
    if any(row[0] is None for row in withheld):
        return None
    return sorted({row[0] for row in withheld})


def matches_native_snapshot_in(conn: sqlite3.Connection, snapshot: dict[str, tuple[int, ...]]) -> bool:
    """Compare only already-authorized SIDs with their exact withheld snapshot."""
    if not snapshot:
        return False
    for native_id, expected in snapshot.items():
        links = conn.execute('SELECT chat_id FROM dsh_chat_links WHERE native_id=?', (native_id,)).fetchall()
        if len(links) != 1:
            return False
        withheld = withheld_sequences_in(conn, links[0][0])
        if withheld is None or tuple(withheld) != expected:
            return False
    return True
