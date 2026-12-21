"""Native Lifetime public behavior with owned, offline POSIX children."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import apps.aiops_dsh_runtime.native_lifetime as lifetime
from apps.aiops_dsh_runtime.lifecycle_budget import Deadline
from apps.aiops_dsh_runtime.native_lifetime import CONTROL, NativeRoot, NativeRootBusy


def launch(lease, code):
    return subprocess.Popen([sys.executable, "-I", "-S", lifetime.__file__,
                             sys.executable, "-I", "-S", "-c", code],
                            env={**os.environ, **lease.env}, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)


def stop(child):
    if child.poll() is None:
        child.kill()
    child.communicate(timeout=3)


def test_second_owner_is_refused_while_first_holds_root(tmp_path):
    root = NativeRoot.acquire(tmp_path)
    inode = (root.directory / "owner.lock").stat().st_ino
    try:
        with pytest.raises(NativeRootBusy):
            NativeRoot.acquire(tmp_path)
    finally:
        assert root.close()
    replacement = NativeRoot.acquire(tmp_path)
    assert (replacement.directory / "owner.lock").stat().st_ino == inode
    assert replacement.close()


def test_close_closes_admission_but_keeps_unfinished_launch_owner(tmp_path):
    root = NativeRoot.acquire(tmp_path)
    lease = root.lease()
    with root.launching(lease):
        assert not root.close()
        with pytest.raises(NativeRootBusy):
            root.lease()
        assert root.retire(lease, deadline=Deadline.after(.1)) == "unknown"
        with pytest.raises(NativeRootBusy):
            NativeRoot.acquire(tmp_path)
    assert root.retire(lease, deadline=Deadline.after(1)) == "retired"
    assert root.close()


def test_retire_reports_retired_only_after_all_holders_exit(tmp_path):
    root = NativeRoot.acquire(tmp_path)
    lease = root.lease()
    child = launch(lease, "import time; time.sleep(30)")
    try:
        root.wait_ready(lease, deadline=Deadline.after(3))
        assert root.held(lease)
        assert not root.close()
        assert root.retire(lease, deadline=Deadline.after(2)) == "retired"
        assert child.wait(timeout=3) == -signal.SIGTERM
        assert not root.held(lease)
        assert root.close()
    finally:
        stop(child)


def test_retire_escalates_to_process_group_and_reports_unknown_at_deadline(tmp_path):
    root = NativeRoot.acquire(tmp_path)
    lease = root.lease()
    child = launch(lease, "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(30)")
    try:
        assert child.stdout.readline().strip() == "ready"
        root.wait_ready(lease, deadline=Deadline.after(3))
        assert root.retire(lease, deadline=Deadline.after(0)) == "unknown"
        started = time.monotonic()
        assert root.retire(lease, deadline=Deadline.after(.6)) == "retired"
        assert .25 <= time.monotonic() - started < 1.2
        assert child.wait(timeout=3) == -signal.SIGKILL
        assert root.close()
    finally:
        stop(child)


@pytest.mark.parametrize("record", [{}, {"state": "ready", "pid": 1, "pgid": 1, "birth": "old"}])
def test_partial_or_stale_record_never_signals_a_guessed_group(tmp_path, monkeypatch, record):
    root = NativeRoot.acquire(tmp_path)
    lease = root.lease()
    # A holder can outlive its leader/record. Busy is sufficient to retain it,
    # but insufficient authority to guess a process group.
    child = subprocess.Popen([sys.executable, "-c",
        "import fcntl,os,sys,time; f=open(sys.argv[1],'r+'); fcntl.flock(f,2); print('held',flush=True); time.sleep(30)",
        str(lease.path)], stdout=subprocess.PIPE, text=True)
    signals = []
    try:
        assert child.stdout.readline().strip() == "held"
        lease.path.write_text(json.dumps({"token": lease.token, **record}))
        monkeypatch.setattr(os, "killpg", lambda *args: signals.append(args))
        assert root.retire(lease, deadline=Deadline.after(.08)) == "unknown"
        assert signals == []
        assert not root.close()
    finally:
        child.kill()
        child.wait(timeout=3)
        child.stdout.close()
    assert root.retire(lease, deadline=Deadline.after(1)) == "retired"
    assert root.close()


def test_late_launcher_after_owner_change_exits_before_exec(tmp_path):
    root = NativeRoot.acquire(tmp_path)
    lease = root.lease()
    assert root.retire(lease, deadline=Deadline.after(1)) == "retired"
    assert root.close()
    replacement = NativeRoot.acquire(tmp_path)
    marker = tmp_path / "must-not-exec"
    child = launch(lease, f"from pathlib import Path; Path({str(marker)!r}).touch()")
    try:
        assert child.wait(timeout=3) != 0
        assert not marker.exists()
    finally:
        stop(child)
        assert replacement.close()


def test_revoke_keeps_same_inode_locked_until_unlink(tmp_path, monkeypatch):
    root = NativeRoot.acquire(tmp_path)
    lease = root.lease()
    original = Path.unlink
    observed = []

    def unlink(path, *args, **kwargs):
        if path == lease.path:
            child = launch(lease, "raise AssertionError('must not exec')")
            try:
                observed.append(child.wait(timeout=3))
            finally:
                stop(child)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert root.retire(lease, deadline=Deadline.after(4)) == "retired"
    assert observed and observed[0] != 0
    assert root.close()


def test_launcher_removes_lease_variable_before_exec(tmp_path):
    root = NativeRoot.acquire(tmp_path)
    lease = root.lease()
    child = launch(lease, "import os,json; print(json.dumps(dict(os.environ)))")
    try:
        stdout, stderr = child.communicate(timeout=3)
        assert child.returncode == 0, stderr
        assert not set(json.loads(stdout)) & set(CONTROL)
        assert root.retire(lease, deadline=Deadline.after(1)) == "retired"
        assert root.close()
    finally:
        stop(child)


def test_unfinished_close_attempt_retains_owner_even_after_holder_exit(tmp_path):
    root = NativeRoot.acquire(tmp_path)
    lease = root.lease()
    lease.closing = True
    assert root.retire(lease, deadline=Deadline.after(.1)) == "unknown"
    assert not root.close()
    with pytest.raises(NativeRootBusy):
        NativeRoot.acquire(tmp_path)
    lease.closing = False
    assert root.retire(lease, deadline=Deadline.after(1)) == "retired"
    assert root.close()


def test_stale_complete_record_cannot_authorize_group_signals(tmp_path, monkeypatch):
    root = NativeRoot.acquire(tmp_path)
    lease = root.lease()
    child = launch(lease, "import time; time.sleep(30)")
    signals = []
    try:
        root.wait_ready(lease, deadline=Deadline.after(3))
        row = json.loads(lease.path.read_text())
        row["birth"] = "obsolete generation of this numeric PID"
        lease.path.write_text(json.dumps(row))
        monkeypatch.setattr(os, "killpg", lambda *args: signals.append(args))
        assert root.retire(lease, deadline=Deadline.after(.08)) == "unknown"
        assert not signals and root.held(lease)
    finally:
        stop(child)
    assert root.retire(lease, deadline=Deadline.after(1)) == "retired"
    assert root.close()


def test_leader_exit_does_not_retire_a_descendant_holder_or_guess_stale_group(tmp_path, monkeypatch):
    root = NativeRoot.acquire(tmp_path)
    lease = root.lease()
    child = launch(lease, """
import os,time
descendant=os.fork()
if descendant:
    print(descendant,flush=True)
    os._exit(0)
time.sleep(.5)
os._exit(0)
""")
    signals = []
    try:
        descendant = int(child.stdout.readline())
        assert descendant > 1 and child.wait(timeout=3) == 0
        assert root.held(lease)
        monkeypatch.setattr(os, "killpg", lambda *args: signals.append(args))
        assert root.retire(lease, deadline=Deadline.after(.08)) == "unknown"
        assert signals == [] and not root.close()
        assert root.retire(lease, deadline=Deadline.after(2)) == "retired"
        assert root.close()
    finally:
        stop(child)  # communicate also observes descendant pipe EOF.
