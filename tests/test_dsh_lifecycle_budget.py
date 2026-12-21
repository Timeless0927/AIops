"""Public local deadline/operation ownership, with real controlled threads."""
import threading
import time

import pytest

from apps.aiops_dsh_runtime.lifecycle_budget import Deadline, DeadlineExpired, LifecyclePolicy
from apps.aiops_dsh_runtime.lifecycle_operations import LifecycleOperations


def test_nested_stage_caps_never_restart_root_deadline():
    now = [100.0]
    root = Deadline.after(60, reserve=20, clock=lambda: now[0])
    now[0] += 35
    stage = root.limited_by(30)
    assert stage.remaining() == 5
    assert stage.root is root.root
    assert stage.cleanup().remaining() == 25
    now[0] += 5
    with pytest.raises(DeadlineExpired):
        stage.check()
    assert root.cleanup().remaining() == 20
    assert root.cleanup().limited_by(2).remaining() == 2
    policy = LifecyclePolicy()
    assert policy.configuration_seconds == 60 and policy.verification_seconds == 180
    for bad in (-1, float("inf"), float("nan"), True):
        with pytest.raises(ValueError):
            Deadline.after(bad)


def test_timed_out_call_keeps_late_acquisition_and_same_cleanup_owner():
    workers = []
    def launch(thread):
        workers.append(thread)
        thread.start()
    operations = LifecycleOperations(start_thread=launch)
    owner = object()
    entered, release = threading.Event(), threading.Event()
    acquired, calls = [], []
    resource = object()
    def create():
        calls.append("factory")
        entered.set()
        release.wait()
        return resource
    try:
        with operations.scope(Deadline.after(.03)):
            with pytest.raises(DeadlineExpired):
                operations.call(owner, "factory", create, acquired=acquired.append)
        assert entered.is_set()
        assert operations.snapshot() == {"pending": 1, "running": 1, "expired": 1, "native_exit": "unknown"}
        with operations.scope(Deadline.after(.01)):
            with pytest.raises(DeadlineExpired):
                operations.call(owner, "factory", create, acquired=acquired.append)
        assert calls == ["factory"] and acquired == []
        release.set()
        with operations.scope(Deadline.after(1)):
            assert operations.call(owner, "factory", create, acquired=acquired.append) is resource
        assert acquired == [resource] and calls == ["factory"]
        assert operations.snapshot()["pending"] == 0
    finally:
        release.set()
        operations.settle(Deadline.after(1))
        operations.collect()
        for worker in workers:
            worker.join(1)
            assert not worker.is_alive()


def test_pending_close_is_observed_twice_without_duplicate_stop_effect():
    operations = LifecycleOperations()
    release, entered = threading.Event(), threading.Event()
    calls = []
    owner = object()
    def close():
        calls.append(owner)
        entered.set()
        release.wait()
    try:
        for _ in range(2):
            with operations.scope(Deadline.after(.02)):
                with pytest.raises(DeadlineExpired):
                    operations.call(owner, "close", close)
        assert entered.is_set() and calls == [owner]
        release.set()
        with operations.scope(Deadline.after(1)):
            assert operations.call(owner, "close", close) is None
        assert calls == [owner] and not operations.snapshot()["pending"]
    finally:
        release.set()
        operations.settle(Deadline.after(1))
        operations.collect()


def test_capacity_and_same_call_reentry_do_not_drop_existing_attempt():
    operations = LifecycleOperations(capacity=1)
    owner = object()
    with operations.scope(Deadline.after(1)):
        def reenter():
            with pytest.raises(RuntimeError):
                operations.call(owner, "reenter", lambda: None)
            with pytest.raises(DeadlineExpired):
                operations.call(object(), "overflow", lambda: None)
        operations.call(owner, "reenter", reenter)
    assert not operations.snapshot()["pending"]


def test_expired_queued_attempt_never_starts_a_new_effect():
    release = threading.Event()
    calls = []
    def launch(thread):
        original = thread.run
        def delayed():
            release.wait()
            original()
        thread.run = delayed
        thread.start()
    operations = LifecycleOperations(start_thread=launch)
    owner = object()
    try:
        with operations.scope(Deadline.after(.02)):
            with pytest.raises(DeadlineExpired):
                operations.call(owner, "queued", lambda: calls.append('effect'))
        release.set()
        error = None
        with operations.scope(Deadline.after(1)):
            try:
                operations.call(owner, "queued", lambda: calls.append('replacement'))
            except DeadlineExpired as caught:
                error = caught
        assert calls == [], 'PUBLIC_EXPIRED_OPERATION_STARTED_EFFECT'
        assert isinstance(error, DeadlineExpired)
        assert operations.snapshot()['pending'] == 0
    finally:
        release.set()
        operations.settle(Deadline.after(1))
        operations.collect()
