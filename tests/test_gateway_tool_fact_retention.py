"""Controlled time retention, independent of user traffic, preserving audit data."""
import ast
from pathlib import Path
import re
import threading


from apps.aiops_k8s_gateway import tool_fact_retention_runtime as runtime
from tool_access_fixtures import tool_state, rows


def test_purge_expired_payloads_keeps_calls_registry_display_and_anchors(tmp_path):
    f = tool_state(tmp_path)
    first, second = f.invoke()["fact"], f.invoke()["fact"]
    before = {table: rows(f, table) for table in (
        "tool_calls", "tool_registrations", "tool_registration_events", "tool_session_anchors")}
    expiry = rows(f, "tool_fact_payloads")[0]["chat_expires_at"]
    assert f.core.purge_expired_payloads(expiry - 0.001) == 0
    assert f.core.purge_expired_payloads(expiry, limit=1) == 1
    assert len(rows(f, "tool_fact_payloads")) == 1
    assert f.core.purge_expired_payloads(expiry, limit=1) == 1
    assert f.core.purge_expired_payloads(expiry, limit=1) == 0
    assert rows(f, "tool_fact_payloads") == []
    for table, values in before.items():
        assert rows(f, table) == values
    assert {first["fact_id"], second["fact_id"]} == {c["fact_id"] for c in before["tool_calls"]}


def test_runtime_purges_without_chat_or_fact_access(tmp_path):
    f = tool_state(tmp_path)
    f.invoke()
    expiry = rows(f, "tool_fact_payloads")[0]["chat_expires_at"]
    f.state.now[0] = expiry
    stop = threading.Event()
    class StopAfterPass:
        def is_set(self):
            return stop.is_set()
        def wait(self, seconds):
            assert seconds == 60
            stop.set()
    worker = runtime.start(f.core, stop_event=StopAfterPass(), clock=lambda: f.state.now[0])
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert rows(f, "tool_fact_payloads") == []
    assert rows(f, "tool_calls")[0]["state"] == "fetched"


def test_runtime_uses_fixed_minute_interval_and_at_most_ten_batches():
    now, calls, waits, stopped = [10], [], [], [False]
    class Owner:
        def purge_expired_payloads(self, timestamp, *, limit):
            calls.append((timestamp, limit))
            return limit
    class Stop:
        def is_set(self):
            return stopped[0]
        def wait(self, seconds):
            waits.append(seconds)
            now[0] += seconds
            stopped[0] = len(waits) == 2
    worker = runtime.start(Owner(), stop_event=Stop(), clock=lambda: now[0])
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert calls == [(10, 500)] * 10 + [(70, 500)] * 10
    assert waits == [60, 60]


def test_runtime_recovers_on_next_minute_after_cleanup_failure(caplog):
    calls, stopped = [], [False]
    class Owner:
        def purge_expired_payloads(self, timestamp, *, limit):
            calls.append(timestamp)
            if len(calls) == 1:
                raise RuntimeError("storage failure")
            return 0
    class Stop:
        def is_set(self):
            return stopped[0]
        def wait(self, seconds):
            stopped[0] = len(calls) == 2
    worker = runtime.start(Owner(), stop_event=Stop(), clock=lambda: 20)
    worker.join(timeout=5)
    assert not worker.is_alive() and calls == [20, 20]
    assert "Tool fact payload retention failed" in caplog.text


def test_chat_expires_immutable_static_update_paths():
    """Guard the explicit ADR assumption, including interpolated SET assignments."""
    source = Path("apps/aiops_k8s_gateway/chat_sessions.py").read_text()
    tree = ast.parse(source)
    updates = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "execute" or not node.args:
            continue
        expression = node.args[0]
        text = ast.get_source_segment(source, expression)
        if not re.search(r"UPDATE\s+chat_sessions\s+SET", text, re.I):
            continue
        updates.append(text)
        assert "expires_at" not in text
        if isinstance(expression, ast.JoinedStr):
            # The sole dynamic update builds SET names in the same function.
            function = next(fn for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)
                            and fn.lineno <= node.lineno <= fn.end_lineno)
            assert "expires_at" not in ast.get_source_segment(source, function)
    assert updates


def test_main_retention_assembly_needs_no_runtime_credentials(monkeypatch, tmp_path):
    from apps.aiops_k8s_gateway import main
    from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
    from tool_access_fixtures import tool_state
    f = tool_state(tmp_path)
    monkeypatch.setattr(main, "_DATABASE", f.state.database)
    monkeypatch.setattr(main, "_CONNECTOR_ENROLLMENTS", f.state.enrollments)
    monkeypatch.setattr(main, "_CONNECTOR_COMMANDS", f.state.commands)
    monkeypatch.setattr(main, "ChatSessions", lambda _: ChatSessions(f.state.database, clock=lambda: f.state.now[0]))
    monkeypatch.setenv("AIOPS_DSH_SIGNING_KEY_PATH", str(tmp_path / "nonexistent.pem"))
    main._dsh_tool_access.cache_clear()
    try:
        owner = main._dsh_tool_access()
        assert owner.purge_expired_payloads(f.state.now[0]) == 0
    finally:
        main._dsh_tool_access.cache_clear()


def test_purge_keeps_investigation_payload_without_expiry(tmp_path, monkeypatch):
    from dsh_investigation_fixtures import setup, ingest
    from apps.aiops_k8s_gateway.tool_access import ToolPrincipal
    state, incidents, _, _ = setup(tmp_path)
    _, investigation_id = ingest(incidents, monkeypatch)
    f = tool_state(tmp_path, state=state)
    f.contexts[investigation_id] = "native-alert"
    scope = state.authorization.authorize_alert_read(investigation_id, request_id="alert-authorize")
    f.grant = f.issue(principal=ToolPrincipal("alert", scope.actor_id, alert_investigation_id=investigation_id),
        scope=scope, context_id=investigation_id, native_id="native-alert", context_kind="investigation")
    result = f.invoke(f.call(native_id="native-alert"))
    assert f.core.purge_expired_payloads(state.now[0] + 10000000) == 0
    payload = rows(f, "tool_fact_payloads")[0]
    assert payload["fact_id"] == result["fact"]["fact_id"] and payload["chat_expires_at"] is None
