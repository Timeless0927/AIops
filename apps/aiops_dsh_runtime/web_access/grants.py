"""Validate and atomically publish Gateway-owned short-lived native read grants."""
from copy import deepcopy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile
import threading


@dataclass(frozen=True)
class HostWebAccess:
    """Trusted assembly paths shared by history and input Hosts, never probes."""
    key_file: Path
    grants_file: Path

    def __post_init__(self):
        for name in ('key_file', 'grants_file'):
            path = Path(getattr(self, name))
            if not path.is_absolute():
                raise ValueError('Host access requires absolute trusted paths')
            object.__setattr__(self, name, path)


class AtomicGrantPublisher:
    """One runtime's actor snapshots; a successful replace commits memory."""

    def __init__(self, directory):
        directory = Path(directory).resolve()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
        self.grants_file = directory / 'grants.json'
        self._snapshot = {}
        self._lock = threading.Lock()
        self._replace({})  # A new runtime never restores the previous grants.

    def __call__(self, value):
        with self._lock:
            snapshot = {**self._snapshot, value['actor']: deepcopy(value)}
            self._replace(snapshot)
            self._snapshot = snapshot

    def _replace(self, snapshot):
        fd, name = tempfile.mkstemp(prefix='.grants-', dir=self.grants_file.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(snapshot, stream, ensure_ascii=True, allow_nan=False, separators=(',', ':'))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.grants_file)
        finally:
            temporary.unlink(missing_ok=True)


class WebGrants:
    def __init__(self, *, clock, publish):
        self.clock, self.publish = clock, publish
        self._revisions = {}
        self._lock = threading.Lock()

    def update(self, value):
        if (not isinstance(value, dict) or set(value) != {'actor', 'rev', 'validUntil', 'sessions'}
                or not isinstance(value['actor'], str) or not 0 < len(value['actor']) <= 200
                or type(value['rev']) is not int or value['rev'] < 1
                or type(value['validUntil']) not in (int, float)
                or not self.clock() < value['validUntil'] <= self.clock()+15
                or not isinstance(value['sessions'], list) or len(value['sessions']) > 1000):
            raise ValueError('Invalid DSH web grant')
        seen = set()
        for item in value['sessions']:
            if (not isinstance(item, dict) or set(item) != {'nativeId', 'title', 'withheld'}
                    or not isinstance(item['nativeId'], str) or not 0 < len(item['nativeId']) <= 200
                    or item['nativeId'] in seen or not isinstance(item['title'], str)
                    or len(item['title']) > 1000 or not isinstance(item['withheld'], list)
                    or any(type(n) is not int or n < 0 for n in item['withheld'])):
                raise ValueError('Invalid DSH web grant session')
            seen.add(item['nativeId'])
        with self._lock:
            if value['rev'] < self._revisions.get(value['actor'], 0):
                raise ValueError('Stale DSH web grant revision')
            self.publish(value)
            self._revisions[value['actor']] = value['rev']
        return {'accepted': True}
