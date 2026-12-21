"""Absolute local observation deadlines; expiry is never an exit certificate."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import time


class DeadlineExpired(TimeoutError):
    code = "runtime_unavailable"


def _seconds(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError("A deadline requires finite nonnegative seconds")
    return float(value)


@dataclass(frozen=True)
class Deadline:
    expires_at: float
    work_until: float
    clock: object = field(repr=False, compare=False)
    root: object = field(default_factory=object, repr=False, compare=False)

    @classmethod
    def after(cls, seconds, *, reserve=0, clock=time.monotonic):
        seconds, reserve = _seconds(seconds), _seconds(reserve)
        if reserve > seconds:
            raise ValueError("Cleanup reserve exceeds the total budget")
        now = clock()
        if not math.isfinite(now):
            raise ValueError("Invalid monotonic clock")
        return cls(now + seconds, now + seconds - reserve, clock)

    def remaining(self):
        return max(0.0, self.work_until - self.clock())

    def check(self):
        if self.remaining() <= 0:
            raise DeadlineExpired("Local operation deadline expired; ownership is unresolved")

    def limited_by(self, seconds):
        end = min(self.expires_at, self.clock() + _seconds(seconds))
        return Deadline(end, min(self.work_until, end), self.clock, self.root)

    def cleanup(self):
        return Deadline(self.expires_at, self.expires_at, self.clock, self.root)

    def within(self, parent):
        return Deadline(min(self.expires_at, parent.expires_at), min(self.work_until, parent.work_until),
                        parent.clock, parent.root)


@dataclass(frozen=True)
class LifecyclePolicy:
    configuration_seconds: float = 60
    verification_seconds: float = 180
    cleanup_seconds: float = 20
    drain_seconds: float = 15
    close_seconds: float = 20
    direct_close_seconds: float = 6

    def __post_init__(self):
        for value in vars(self).values():
            _seconds(value)
        if min(self.configuration_seconds, self.verification_seconds) < self.cleanup_seconds:
            raise ValueError("Management budget must include cleanup reserve")

    def management(self, action, clock=time.monotonic):
        return Deadline.after(self.verification_seconds if action == "test" else self.configuration_seconds,
                              reserve=self.cleanup_seconds, clock=clock)
