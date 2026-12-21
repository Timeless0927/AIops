"""Frozen worker scope and actual Gateway configuration assembly without serving."""

import threading
from types import SimpleNamespace

import pytest
from test_gateway_dsh_investigation_reconcile import (
    _batch,
    _old_rows,
    _published,
    setup,
)

from apps.aiops_k8s_gateway.dsh_investigation_runtime import start_dsh_investigations


def test_running_worker_accepts_later_authenticated_alert_without_scope_update(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    old = _batch(incidents, monkeypatch, count=1)
    cutoff = state.now[0]
    before = _old_rows(state.database, old)
    first_poll, alert_ready = threading.Event(), threading.Event()

    class Stop:
        iterations = 0
        def is_set(self):
            return self.iterations >= 3
        def wait(self, _seconds):
            self.iterations += 1
            if self.iterations == 1:
                first_poll.set()
                assert alert_ready.wait(5)

    stop = Stop()
    worker = start_dsh_investigations(core, stop_event=stop, created_after=cutoff,
                                      deployment_target_id=state.target_id)
    try:
        assert first_poll.wait(5)
        state.now[0] += 1
        new = _batch(incidents, monkeypatch, count=2)[-1]
    finally:
        alert_ready.set()
        worker.join(5)
    assert not worker.is_alive()
    assert _published(state.database, new) == ("completed", 1, 1)
    assert len(runtime.inputs) == 1 and _old_rows(state.database, old) == before


def test_worker_freezes_ids_before_starting_thread(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    ids = _batch(incidents, monkeypatch, count=2)
    scope = {ids[1]}
    release = threading.Event()
    class Stop:
        iterations = 0
        def is_set(self):
            assert release.wait(5)
            return self.iterations >= 2
        def wait(self, _seconds):
            self.iterations += 1
    before = _old_rows(state.database, ids[:1])
    worker = start_dsh_investigations(core, stop_event=Stop(), investigation_ids=scope)
    scope.clear()
    scope.add(ids[0])
    release.set()
    worker.join(5)
    assert not worker.is_alive()
    assert _published(state.database, ids[1]) == ("completed", 1, 1)
    assert len(runtime.inputs) == 1 and _old_rows(state.database, ids[:1]) == before


@pytest.mark.parametrize("scope", [None, "[]", '["new-investigation"]', "boundary"])
def test_main_assembles_only_scoped_worker_and_explicit_auto(tmp_path, monkeypatch, scope):
    # Set the owned path before importing main's database-owning assembly.
    monkeypatch.setenv("AIOPS_DATA_DIR", str(tmp_path / "main-data"))
    from apps.aiops_k8s_gateway import main
    for key in ("AIOPS_DSH_AUTOMATIC_INVESTIGATION_ENABLED", "AIOPS_DSH_INVESTIGATION_IDS",
                "AIOPS_DSH_INVESTIGATION_CREATED_AFTER", "AIOPS_DSH_INVESTIGATION_TARGET_ID"):
        monkeypatch.delenv(key, raising=False)
    if scope is not None:
        monkeypatch.setenv("AIOPS_DSH_AUTOMATIC_INVESTIGATION_ENABLED", "true")
        if scope == "boundary":
            monkeypatch.setenv("AIOPS_DSH_INVESTIGATION_CREATED_AFTER", "123.5")
            monkeypatch.setenv("AIOPS_DSH_INVESTIGATION_TARGET_ID", "target-new")
        else:
            monkeypatch.setenv("AIOPS_DSH_INVESTIGATION_IDS", scope)
    state, _, _, runtime = setup(tmp_path)
    monkeypatch.setattr(main, "_DATABASE", state.database)
    monkeypatch.setattr(main.DshRuntimeClient, "from_config", lambda **_: runtime)
    monkeypatch.setattr(main, "tool_proxy_enabled", lambda _: False)
    calls = []
    monkeypatch.setattr(main, "_build_parser", lambda: SimpleNamespace(
        parse_args=lambda: SimpleNamespace(host="0.0.0.0", port=0)))
    monkeypatch.setattr(main, "_incident_service", lambda: None)
    monkeypatch.setattr(main, "start_incident_reconciler", lambda *a, **kw: None)
    monkeypatch.setattr(main, "start_dsh_investigations", lambda core, **kw: calls.append((core, kw)))
    monkeypatch.setattr(main, "_dsh_change_planning", lambda: "planning")
    monkeypatch.setattr(main, "start_change_planning", lambda owner: calls.append(owner))
    monkeypatch.setattr(main.notification_requests, "start_notification_handoff", lambda *a, **kw: None)
    monkeypatch.setattr(main, "_dsh_tool_access", lambda: None)
    monkeypatch.setattr(main.tool_fact_retention_runtime, "start", lambda *a, **kw: SimpleNamespace(join=lambda **kw: None))
    monkeypatch.setattr(main, "_observability_runtime", lambda: SimpleNamespace(start=lambda *_: None, close=lambda: None))
    monkeypatch.setattr(main, "start_tool_callback", lambda *a: None)
    monkeypatch.setattr(main, "serve", lambda *a, **kw: None)
    main.main()
    core, options = calls[0]
    assert core.automatic_investigation_enabled is (scope is not None)
    assert len(calls) == (2 if scope is None else 1)
    assert options["investigation_ids"] == (
        frozenset() if scope == "[]" else frozenset({"new-investigation"}) if scope and scope != "boundary" else None)
    assert options["created_after"] == (123.5 if scope == "boundary" else None)
    assert options["deployment_target_id"] == ("target-new" if scope == "boundary" else None)


@pytest.mark.parametrize("values", [
    {"AIOPS_DSH_AUTOMATIC_INVESTIGATION_ENABLED": "yes"},
    {"AIOPS_DSH_INVESTIGATION_IDS": "null"},
    {"AIOPS_DSH_INVESTIGATION_IDS": '[""]'},
    {"AIOPS_DSH_INVESTIGATION_CREATED_AFTER": "123"},
    {"AIOPS_DSH_INVESTIGATION_TARGET_ID": "target-new"},
    {"AIOPS_DSH_INVESTIGATION_CREATED_AFTER": "nan", "AIOPS_DSH_INVESTIGATION_TARGET_ID": "target-new"},
])
def test_invalid_scope_fails_before_any_worker_starts(tmp_path, monkeypatch, values):
    monkeypatch.setenv("AIOPS_DATA_DIR", str(tmp_path / "main-data"))
    from apps.aiops_k8s_gateway import main
    for key in ("AIOPS_DSH_AUTOMATIC_INVESTIGATION_ENABLED", "AIOPS_DSH_INVESTIGATION_IDS",
                "AIOPS_DSH_INVESTIGATION_CREATED_AFTER", "AIOPS_DSH_INVESTIGATION_TARGET_ID"):
        monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(main, "_build_parser", lambda: SimpleNamespace(parse_args=lambda: None))
    def forbidden(*a, **kw):
        raise AssertionError("invalid scope started a worker")
    monkeypatch.setattr(main, "start_incident_reconciler", forbidden)
    with pytest.raises(ValueError):
        main.main()
