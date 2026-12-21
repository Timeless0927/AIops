"""Single bounded reconciliation worker; never retries an existing native input."""

from __future__ import annotations

import logging
import threading


def start_dsh_investigations(investigations, *, stop_event=None, interval_seconds=1,
                             investigation_ids: frozenset[str] | None = None,
                             created_after: float | None = None, deployment_target_id: str | None = None):
    stop = stop_event or threading.Event()
    scope = None if investigation_ids is None else frozenset(investigation_ids)

    def reconcile():
        while not stop.is_set():
            try:
                investigations.reconcile_due(investigation_ids=scope, created_after=created_after,
                                             deployment_target_id=deployment_target_id)
            except Exception:
                logging.exception("Investigation dsh reconciliation failed")
            stop.wait(interval_seconds)

    worker = threading.Thread(target=reconcile, name="dsh-investigations", daemon=True)
    worker.start()
    return worker
