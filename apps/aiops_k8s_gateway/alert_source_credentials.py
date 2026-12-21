"""Concrete, bounded trusted-ref file adapter; no request-selected secret locations."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from aiops.contracts.alert_sources import AlertSourceError, digest, identifier


def _read(path, limit):
    try:
        with Path(path).open("rb") as stream:
            data = stream.read(limit + 1)
    except OSError:
        raise AlertSourceError("credential_unavailable", "Credential material unavailable") from None
    if not 0 < len(data) <= limit:
        raise AlertSourceError("credential_unavailable", "Credential material size invalid")
    return data


@dataclass(frozen=True)
class Credential:
    generation: str
    mode: str
    identity_digest: str
    secret: bytes = field(repr=False)


class AlertSourceCredentials:
    """Load once from trusted startup input; read pinned secrets on each resolution."""

    def __init__(self, entries=()):
        self._entries = {}
        owners, hashes = set(), set()
        for raw in entries:
            if not isinstance(raw, dict) or set(raw) != {"ref", "source_id", "generation", "mode", "secret_file", "secret_sha256"}:
                raise AlertSourceError("credential_unavailable", "Invalid trusted credential entry")
            entry = dict(raw)
            for key in ("ref", "source_id", "generation"):
                identifier(entry[key])
            if (not isinstance(entry["mode"], str) or entry["mode"] not in {"bearer", "hmac"}
                    or not isinstance(entry["secret_file"], str)
                    or not Path(entry["secret_file"]).is_absolute()
                    or not isinstance(entry["secret_sha256"], str)
                    or not re.fullmatch(r"[a-f0-9]{64}", entry["secret_sha256"])):
                raise AlertSourceError("credential_unavailable", "Invalid trusted credential binding")
            owner = (entry["source_id"], entry["generation"])
            if entry["ref"] in self._entries or owner in owners or entry["secret_sha256"] in hashes:
                raise AlertSourceError("credential_unavailable", "Credential bindings must be dedicated and unique")
            owners.add(owner)
            hashes.add(entry["secret_sha256"])
            self._entries[entry["ref"]] = entry
        if len(self._entries) > 64:
            raise AlertSourceError("credential_unavailable", "Too many credential bindings")

    @classmethod
    def from_file(cls, path):
        if not path:
            return cls()
        try:
            entries = json.loads(_read(path, 65536))
        except (ValueError, UnicodeError, RecursionError):
            raise AlertSourceError("credential_unavailable", "Invalid trusted credential JSON") from None
        if not isinstance(entries, list) or len(entries) > 64:
            raise AlertSourceError("credential_unavailable", "Invalid trusted credential table")
        return cls(entries)

    def resolve(self, source_id, ref, mode):
        entry = self._entries.get(ref)
        if entry is None or entry["source_id"] != source_id or entry["mode"] != mode:
            raise AlertSourceError("credential_unavailable", "No dedicated credential binding")
        secret = _read(entry["secret_file"], 4096)
        if hashlib.sha256(secret).hexdigest() != entry["secret_sha256"]:
            raise AlertSourceError("credential_unavailable", "Credential generation drift")
        if mode == "bearer" and (not secret.isascii() or any(c <= 32 or c >= 127 for c in secret)):
            raise AlertSourceError("credential_unavailable", "Bearer credential must be a token")
        identity = digest({k: entry[k] for k in ("source_id", "generation", "mode", "secret_sha256")})
        return Credential(entry["generation"], mode, identity, secret)
