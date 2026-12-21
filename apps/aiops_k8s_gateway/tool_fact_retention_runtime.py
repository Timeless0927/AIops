"""Bounded periodic cleanup independent of Chat or fact read traffic."""
import logging
import threading
import time


def start(tool_access, *, stop_event=None, clock=time.time):
    stop = stop_event or threading.Event()

    def purge():
        while not stop.is_set():
            try:
                now = clock()
                for _ in range(10):
                    if stop.is_set() or tool_access.purge_expired_payloads(now, limit=500) < 500:
                        break
            except Exception:
                logging.exception("Tool fact payload retention failed")
            stop.wait(60)

    worker = threading.Thread(target=purge, name="tool-fact-retention", daemon=True)
    worker.start()
    return worker
