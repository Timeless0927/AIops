"""POSIX root/child leases. Retirement revokes a lease; it never proves flush.

The same file is the stdlib-only launcher used after the SDK's env-i wrapper.
No SDK internals, model loop, business state or durable job ledger live here.
"""
from __future__ import annotations

import fcntl
import json
import os
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

CONTROL = ("AIOPS_NATIVE_LEASE", "AIOPS_NATIVE_TOKEN", "AIOPS_NATIVE_PARENT")


class NativeRootBusy(RuntimeError):
    pass


def _identity(fd):
    s = os.fstat(fd)
    if not stat.S_ISREG(s.st_mode):
        raise NativeRootBusy("Native lock is not a regular file")
    return s.st_dev, s.st_ino


def _same_file(fd, path):
    s = path.lstat()
    return stat.S_ISREG(s.st_mode) and (s.st_dev, s.st_ino) == _identity(fd)


def _open(path, flags=0):
    return os.open(path, os.O_RDWR | os.O_NOFOLLOW | flags, 0o600)


def _read(fd):
    value = json.loads(os.pread(fd, 4096, 0))
    if not isinstance(value, dict):
        raise ValueError("Invalid native lease record")  # noqa: TRY004 - malformed on-disk JSON
    return value


def _write(fd, value):
    raw = json.dumps(value, separators=(",", ":")).encode()
    os.ftruncate(fd, 0)
    os.pwrite(fd, raw, 0)


def _group_identity(pid, timeout=1):
    """Read only this recorded leader's start identity; missing/partial means unknown.

    A group number alone can be stale after SDK close reaped its leader. Never
    signal such a group, even when another holder still owns the lease.
    """
    try:
        if pid <= 1 or os.getpgid(pid) != pid or os.getsid(pid) != pid:
            return None
        result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "lstart=", "-o", "pgid="],
                                capture_output=True, text=True, timeout=timeout, check=False,
                                env={"PATH": os.defpath, "LC_ALL": "C"})
        fields = result.stdout.split()
        if result.returncode or len(fields) != 6 or int(fields[-1]) != pid:
            return None
        return " ".join(fields)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


@dataclass(eq=False)
class NativeLease:
    root: NativeRoot
    path: Path
    token: str
    inode: tuple
    launching: bool = False
    closing: bool = False
    retired: bool = False

    @property
    def env(self):
        return dict(zip(CONTROL, (str(self.path), self.token, str(self.root.pid))))


class NativeRoot:
    def __init__(self, directory, fd):
        self.directory, self._fd = directory, fd
        self.pid = os.getpid()
        self._leases = set()
        self._lock = threading.RLock()
        self._closing = False

    @classmethod
    def acquire(cls, dsh_home):
        directory = Path(dsh_home).resolve() / ".aiops-native"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / "owner.lock"
        fd = _open(path, os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not _same_file(fd, path):
                raise NativeRootBusy("Native owner inode changed")
            # Revoke on the SAME locked descriptor, never held() then unlink().
            for lease in directory.glob("lease-*.lock"):
                child_fd = _open(lease)
                try:
                    fcntl.flock(child_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if not _same_file(child_fd, lease):
                        raise NativeRootBusy("Native lease inode changed")
                    lease.unlink()
                finally:
                    os.close(child_fd)
            return cls(directory, fd)
        except BaseException as exc:
            os.close(fd)
            if isinstance(exc, (BlockingIOError, FileNotFoundError)):
                raise NativeRootBusy("Native root has an owner or orphan holder") from exc
            raise

    def _check(self):
        if (self._closing or self._fd is None or self.pid != os.getpid()
                or not _same_file(self._fd, self.directory / "owner.lock")):
            raise NativeRootBusy("Native root is closed or changed")

    def lease(self):
        with self._lock:
            self._check()
            token = secrets.token_hex(24)
            path = self.directory / f"lease-{token}.lock"
            fd = _open(path, os.O_CREAT | os.O_EXCL)
            try:
                _write(fd, {"token": token, "parent": self.pid, "state": "reserved"})
                lease = NativeLease(self, path, token, _identity(fd))
                self._leases.add(lease)
                return lease
            finally:
                os.close(fd)

    @contextmanager
    def launching(self, lease):
        with self._lock:
            self._check()
            if lease not in self._leases or lease.retired or lease.launching:
                raise NativeRootBusy("Lease cannot launch")
            lease.launching = True
        try:
            yield
        finally:
            with self._lock:
                lease.launching = False

    def held(self, lease):
        with self._lock:
            if lease not in self._leases or lease.retired:
                return False
            try:
                fd = _open(lease.path)
                try:
                    if _identity(fd) != lease.inode or not _same_file(fd, lease.path):
                        raise NativeRootBusy("Lease inode changed")
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return True
                    return False
                finally:
                    os.close(fd)
            except FileNotFoundError:
                raise NativeRootBusy("Unretired lease disappeared") from None

    def wait_ready(self, lease, *, deadline):
        while deadline.remaining() > 0:
            try:
                fd = _open(lease.path)
                try:
                    row = _read(fd)
                    same = _identity(fd) == lease.inode and _same_file(fd, lease.path)
                finally:
                    os.close(fd)
                pid = row.get("pid")
                if (same and row.get("token") == lease.token and row.get("state") == "ready"
                        and row.get("parent") == self.pid and type(pid) is int and pid > 1
                        and row.get("pgid") == pid and isinstance(row.get("birth"), str)
                        and row["birth"] and self.held(lease)):
                    return
            except (ValueError, OSError):
                pass
            time.sleep(min(.01, deadline.remaining()))
        raise NativeRootBusy("Launcher did not hand off its lease")

    def retire(self, lease, *, deadline):
        # Fixed escalation instant, measured once against the caller's deadline.
        escalation = deadline.clock() + deadline.remaining() / 2
        sent = set()
        while deadline.remaining() > 0:
            with self._lock:
                if lease.retired:
                    return "retired"
                if lease not in self._leases or lease.launching:
                    return "unknown"
                try:
                    fd = _open(lease.path)
                    try:
                        if _identity(fd) != lease.inode or not _same_file(fd, lease.path):
                            return "unknown"
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            try:
                                row = _read(fd)
                            except (ValueError, OSError):
                                row = {}
                            sig = signal.SIGKILL if deadline.clock() >= escalation else signal.SIGTERM
                            pid = row.get("pid")
                            if (sig not in sent and row.get("token") == lease.token
                                    and row.get("parent") == self.pid
                                    and row.get("state") == "ready" and type(pid) is int
                                    and row.get("pgid") == pid and row.get("birth") is not None
                                    and _group_identity(pid, min(.1, deadline.remaining())) == row["birth"]):
                                # Best effort only; a signal/ESRCH is not retirement.
                                try:
                                    os.killpg(pid, sig)
                                except ProcessLookupError:
                                    pass
                                sent.add(sig)
                        else:
                            if lease.closing:
                                return "unknown"
                            if not _same_file(fd, lease.path):
                                return "unknown"
                            lease.path.unlink()  # still holds the same inode lock
                            lease.retired = True
                            self._leases.remove(lease)
                            return "retired"
                    finally:
                        os.close(fd)
                except (OSError, ValueError):
                    return "unknown"
            time.sleep(min(.01, deadline.remaining()))
        return "unknown"

    def close(self):
        with self._lock:
            self._closing = True
            if self._leases:
                return False
            if self._fd is not None:
                os.close(self._fd)  # owner.lock is never unlinked/replaced
                self._fd = None
            return True


def launch(argv):
    """Lock an existing lease, publish setsid handoff, then exec exactly once."""
    path, token, parent = (os.environ.pop(key) for key in CONTROL)
    path, parent = Path(path), int(parent)
    fd = _open(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        row = _read(fd)
        if (not _same_file(fd, path) or row != {"token": token, "parent": parent, "state": "reserved"}
                or os.getppid() != parent):
            raise NativeRootBusy("Launcher lease is obsolete")
        os.setsid()
        pid = os.getpid()
        birth = _group_identity(pid)
        if birth is None:
            raise NativeRootBusy("Launcher group identity unavailable")
        _write(fd, {"token": token, "parent": parent, "state": "ready", "pid": pid,
                    "pgid": os.getpgrp(), "birth": birth})
        os.set_inheritable(fd, True)
        os.execv(argv[0], argv)
    finally:
        os.close(fd)


if __name__ == "__main__":
    launch(sys.argv[1:])
