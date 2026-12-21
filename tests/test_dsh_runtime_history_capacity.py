from __future__ import annotations

import json
from pathlib import Path
import subprocess
import threading
import time

from apps.aiops_dsh_runtime.native_history import HISTORY_NOTIFICATION, NativeHistoryBridge


_NODE_PROBE = r'''
import { promises as fs } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const plugin = await import(pathToFileURL(process.argv[2]).href)
const mode = process.argv[3]
const root = await fs.mkdtemp(path.join(os.tmpdir(), 'dsh-history-capacity-'))
const requestDir = path.join(root, 'requests')
const actualRoot = await fs.realpath(root)
const sessionsRoot = path.join(actualRoot, 'sessions')
await fs.mkdir(requestDir, { recursive: true })
await fs.mkdir(sessionsRoot, { recursive: true })
const sessionFile = path.join(sessionsRoot, 'native-1.jsonl')
await fs.writeFile(sessionFile, 'native-session\n')
let order = []
let cleanup = null
let captured = []
const originalWrite = process.stdout.write.bind(process.stdout)
process.stdout.write = value => { try { captured.push(JSON.parse(value)) } catch {} ; return true }

const stats = await fs.statfs(sessionsRoot)
const available = Number(stats.bavail) * Number(stats.bsize)
const metadata = mode === 'root' ? { location: { kind: 'jsonl', path: path.join(actualRoot, 'outside.jsonl') } }
  : mode === 'symlink' ? { location: { kind: 'jsonl', path: path.join(sessionsRoot, 'link.jsonl') } }
  : { location: { kind: 'jsonl', path: sessionFile } }
if (mode === 'root') await fs.writeFile(path.join(actualRoot, 'outside.jsonl'), 'outside\n')
if (mode === 'symlink') {
  await fs.rm(path.join(sessionsRoot, 'link.jsonl'), { force: true })
  await fs.symlink(sessionFile, path.join(sessionsRoot, 'link.jsonl'))
}
if (mode === 'oversize') {
  await fs.writeFile(sessionFile, Buffer.alloc(16 * 1024 * 1024 + 1))
}
const context = {
  sessionPersistence: { stat: async () => { order.push('stat'); return metadata } },
  sessionQuery: {
    readSession: async () => {
      order.push('read')
      return { session: { id: 'native-1' }, events: [] }
    },
    traceEvent: async () => ({ sourceEventSeqs: [] }),
  },
  effect: callback => { cleanup = callback(); return cleanup },
}
const freeLimit = mode === 'low-free' ? available + 1 : 256 * 1024 * 1024
plugin.apply(context, { requestDir, sessionsRoot, maxSessionBytes: 16 * 1024 * 1024,
  minFreeBytes: freeLimit })
const request = {
  requestId: '0123456789abcdef0123456789abcdef', sessionId: 'native-1',
  kind: mode === 'low-free' ? 'preflight' : 'view', afterSeq: -1, limit: 50, eventSeq: null,
}
await fs.writeFile(path.join(requestDir, `request-${request.requestId}.json`), JSON.stringify(request))
await new Promise(resolve => setTimeout(resolve, 80))
cleanup?.()
process.stdout.write = originalWrite
originalWrite(JSON.stringify({ mode, order, notifications: captured }) + '\n')
'''


def _run_node(tmp_path: Path, mode: str) -> dict:
    script = tmp_path / "history-capacity-probe.mjs"
    script.write_text(_NODE_PROBE)
    completed = subprocess.run(
        ["node", str(script), str(Path(__file__).parents[1] / "apps/aiops_dsh_runtime/native_history_query.js"), mode],
        check=True, capture_output=True, text=True, timeout=10,
    )
    return json.loads(completed.stdout)


def test_native_stat_gate_precedes_read_and_rejects_root_symlink_and_size(tmp_path):
    regular = _run_node(tmp_path, "regular")
    assert regular["order"] == ["stat", "read"]
    assert regular["notifications"][0]["params"]["ok"] is True

    for mode, expected in (("root", "history_unavailable"),
                           ("symlink", "history_unavailable"),
                           ("oversize", "history_capacity_exceeded")):
        result = _run_node(tmp_path, mode)
        assert result["order"] == ["stat"]
        assert result["notifications"][0]["params"]["code"] == expected


def test_new_input_enforces_real_statfs_low_water_before_read(tmp_path):
    result = _run_node(tmp_path, "low-free")
    assert result["order"] == ["stat"]
    assert result["notifications"][0]["params"]["code"] == "storage_capacity_exceeded"


class _ConcurrentHost:
    def __init__(self, directory: Path):
        self.directory = directory
        self.requests = {}
        self._seen = set()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            for path in self.directory.glob("request-*.json"):
                if path.name in self._seen:
                    continue
                try:
                    request = json.loads(path.read_text())
                except FileNotFoundError:
                    continue
                self._seen.add(path.name)
                self.requests[request["requestId"]] = request
            time.sleep(0.002)

    def subscribe_notifications(self, predicate):
        host = self
        class Subscription:
            def drain(self, receiver):
                for request in list(host.requests.values()):
                    payload = {"requestId": request["requestId"], "ok": True,
                               "result": {"native_id": request["sessionId"], "events": [],
                                          "has_more": False}}
                    notification = type("Notification", (), {
                        "method": HISTORY_NOTIFICATION, "payload": payload})()
                    if predicate(notification):
                        receiver(notification)
            def close(self):
                pass
        return Subscription()

    def close(self):
        self._stop.set()
        self._thread.join(1)


class _BlockingHost:
    """Host seam that holds the first native read until the test releases it."""
    def __init__(self, directory: Path):
        self.directory = directory
        self.entered = threading.Event()
        self.release = threading.Event()

    def subscribe_notifications(self, predicate):
        host = self
        class Subscription:
            def drain(self, receiver):
                for path in host.directory.glob("request-*.json"):
                    request = json.loads(path.read_text())
                    host.entered.set()
                    if not host.release.is_set():
                        continue
                    notification = type("Notification", (), {
                        "method": HISTORY_NOTIFICATION,
                        "payload": {"requestId": request["requestId"], "ok": True,
                                    "result": {"native_id": request["sessionId"], "events": [],
                                               "has_more": False}},
                    })()
                    if predicate(notification):
                        receiver(notification)
            def close(self):
                pass
        return Subscription()


def test_same_bridge_concurrent_queries_stay_within_ten_second_budget(tmp_path):
    bridge = NativeHistoryBridge(tmp_path / "bridge")
    bridge.prepare()
    host = _ConcurrentHost(bridge.request_dir)
    started = time.monotonic()
    try:
        results = []
        errors = []
        def query(index):
            try:
                results.append(bridge.query(host, f"native-{index}", timeout_seconds=10))
            except Exception as error:  # pragma: no cover - failure is asserted below
                errors.append(error)
        threads = [threading.Thread(target=query, args=(index,)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        elapsed = time.monotonic() - started
        assert not errors
        assert len(results) == 4
        assert elapsed < 10
        assert list(bridge.request_dir.iterdir()) == []
    finally:
        host.close()


def test_lock_wait_counts_toward_budget_without_touching_inflight_request(tmp_path):
    bridge = NativeHistoryBridge(tmp_path / "bridge")
    bridge.prepare()
    host = _BlockingHost(bridge.request_dir)
    first = {}

    def first_query():
        try:
            first["result"] = bridge.query(host, "native-first", timeout_seconds=2)
        except Exception as error:  # pragma: no cover - asserted below
            first["error"] = error

    worker = threading.Thread(target=first_query)
    worker.start()
    assert host.entered.wait(1)
    started = time.monotonic()
    try:
        bridge.query(host, "native-second", timeout_seconds=0.05)
    except Exception as error:
        assert getattr(error, "code", None) == "history_unavailable"
    else:  # pragma: no cover - failure is explicit
        raise AssertionError("second query must exhaust its lock budget")
    assert time.monotonic() - started < 0.5
    pending = list(bridge.request_dir.glob("request-*.json"))
    assert len(pending) == 1
    assert json.loads(pending[0].read_text())["sessionId"] == "native-first"
    host.release.set()
    worker.join(2)
    assert not worker.is_alive()
    assert "error" not in first
    assert list(bridge.request_dir.iterdir()) == []
